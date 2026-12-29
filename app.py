"""NFC Workflows for Linux. Tk owns the UI, database and tap state."""

import argparse
from dataclasses import replace
from datetime import datetime
import errno
import os
from pathlib import Path
import queue
import socket
import sqlite3
import subprocess
import threading
import time
import tkinter as tk
from tkinter import font, messagebox, ttk

import desktop
from editor import Editor
from nfc_launcher import TagMonitor
from workflows import KINDS, UNSUPPORTED, Store, TapGate, is_card


BG = "#f5f7fa"
INK = "#142437"
BLUE = "#145aca"
MUTED = "#52647b"
GREEN = "#087354"
AMBER = "#94521b"


def now():
    # Include time spent asleep so old events cannot run on resume.
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def instance_socket():
    """A second menu launch raises the existing window without a second helper."""
    address = f"\0nfc-workflows-{os.getuid()}"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(address)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        with sock:
            sock.settimeout(1)
            sock.connect(address)
        return None
    sock.listen(4)
    sock.setblocking(False)
    return sock


RADIO_OFF = "NFC is switched off. Click Turn on NFC to start the reader."


def radio_issue(enable=False):
    for path in Path("/sys/class/rfkill").glob("rfkill*"):
        try:
            if (path / "name").read_text().strip() != "nfc0":
                continue
            if (path / "hard").read_text().strip() == "1":
                return "NFC is hardware blocked. Check the hardware switch, then retry."
            if (path / "soft").read_text().strip() == "1":
                if not enable:
                    return RADIO_OFF
                index = (path / "index").read_text().strip()
                if not index.isdecimal():
                    return "Cannot identify the NFC radio."
                try:
                    subprocess.run(["/usr/sbin/rfkill", "unblock", index], check=True,
                                   timeout=2, stderr=subprocess.DEVNULL)
                except (OSError, subprocess.SubprocessError):
                    return "Could not enable NFC. Check radio permissions, then retry."
                return radio_issue()
        except OSError:
            continue
    return ""


class Window(tk.Tk):
    def __init__(self, store, instance=None, login=False):
        super().__init__(className="nfc-workflows")
        self.withdraw()
        self.title("NFC Workflows")
        self.store = store
        self.workflows = store.all()
        self.paused = store.paused
        self.gate = TapGate()
        self.monitor = None
        self.generation = 0
        self.ready = False
        self.arm_job = self.lift_job = None
        self.confirming = False
        self.busy = False
        self.editor = None
        self.cancel = threading.Event()
        self.indicator = None
        self.instance = instance
        self.events = queue.SimpleQueue()
        self.source, self.signal = socket.socketpair()
        self.signal.setblocking(False)
        self.tk.createfilehandler(self.source, tk.READABLE, self.receive)
        if instance is not None:
            self.tk.createfilehandler(instance, tk.READABLE, self.reopen)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Control-n>", lambda _: self.edit())
        self.bind("<Escape>", lambda _: self.dashboard() if self.editor else None)
        # Tk and Xft may disagree about DPI. Measure rendered type before sizing it.
        self.font = font.Font(family="Ubuntu", size=14)
        line = self.font.metrics("linespace")
        sw, sh = desktop.screen_bounds(self.winfo_screenwidth(), self.winfo_screenheight())
        self.screen = sw, sh
        self.scale = min(max(1, line / 22, sh / 900), sw / 860, sh / 790)
        self.base_size = max(6, round(14 * self.px(22) / line))
        self.title_font = font.Font(family="Ubuntu", weight="bold")
        self.bold_font = font.Font(family="Ubuntu", weight="bold")
        self.configure(bg=BG)
        self.zoom = store.zoom
        self.styles()
        for key in ("plus", "equal", "KP_Add"):
            self.bind(f"<Control-{key}>", lambda _: self.resize_text(self.zoom + 10))
        for key in ("minus", "KP_Subtract"):
            self.bind(f"<Control-{key}>", lambda _: self.resize_text(self.zoom - 10))
        self.bind("<Control-0>", lambda _: self.resize_text(100))
        self.icon = tk.PhotoImage(file=str(desktop.ICON))
        self.iconphoto(True, self.icon)
        self.logo = tk.PhotoImage(file=str(desktop.BASE / "assets/nfc-signal-header.png"))
        if self.scale < 1.5:
            self.logo = self.logo.subsample(2)
        self.status = tk.StringVar()
        self.info = tk.StringVar(value="Assignments are saved on this computer.")
        self.login = tk.BooleanVar(value=desktop.login_entry().exists())
        self.layout()
        self.bind("<Configure>", self.resized)
        self.dashboard()
        if not login:
            self.deiconify()
        if any(w.enabled for w in self.workflows.values()) and not self.paused:
            self.start_monitor()
        else:
            self.reader_state("Paused" if self.paused else "Ready to pair", MUTED)

    def px(self, value):
        return round(self.scale * value)

    def resize_text(self, percent):
        percent = min(140, max(80, percent))
        if self.zoom != percent:
            self.store.set_zoom(percent)
        self.zoom = percent
        size = round(self.base_size * percent / 100)
        self.font.configure(size=size)
        self.bold_font.configure(size=size)
        self.title_font.configure(size=round(size * 1.25))
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkCaptionFont"):
            font.nametofont(name, root=self).configure(size=size)
        # Grow the window along with the type, keeping room for desktop panels.
        factor = percent / 100
        sw, sh = self.screen
        width = min(self.px(960 * factor), sw - self.px(28))
        height = min(self.px(700 * factor), sh - self.px(95))
        self.update_minimum()
        self.geometry(f"{width}x{height}")
        self.last_width = None
        self.smaller.configure(state="disabled" if percent == 80 else "normal")
        self.larger.configure(state="disabled" if percent == 140 else "normal")
        self.wrap_labels(width)

    def update_minimum(self):
        # Keep one action row visible in the editor. Toolbar padding is fixed
        # even when text is reduced, so only scale the text-dependent share.
        factor = self.zoom / 100
        height = 300 + 315 * factor if self.editor else 240 + 200 * factor
        sw, sh = self.screen
        self.minsize(min(self.px(740 * factor), sw - self.px(28)),
                     min(self.px(height), sh - self.px(95)))

    def wrap_labels(self, width):
        self.hint.configure(wraplength=max(1, width - self.px(56)))
        self.prompt_width = max(1, width - self.px(235))
        if self.editor:
            self.editor.prompt.configure(wraplength=self.prompt_width)

    def resized(self, event):
        if event.widget is self and event.width > 1 and event.width != self.last_width:
            self.last_width = event.width
            self.wrap_labels(event.width)

    def styles(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(".", font=self.font, background=BG, foreground=INK)
        s.configure("Bold.TLabel", font=self.bold_font)
        s.configure("Title.TLabel", font=self.title_font)
        s.configure("Brand.TLabel", font=self.title_font)
        s.configure("Muted.TLabel", foreground=MUTED)
        s.configure("Band.TFrame", background="#e7effc")
        s.configure("Band.TLabel", foreground="#164281", background="#e7effc")
        s.configure("TButton", padding=(self.px(9), self.px(6)), width=0,
                    background="white", bordercolor="#d4ddea", relief="flat")
        s.map("TButton", background=[("active", "#e9eff7")],
              foreground=[("disabled", "#8b9bad")])
        s.configure("Primary.TButton", background=BLUE, foreground="white",
                    bordercolor=BLUE, font=self.bold_font)
        s.map("Primary.TButton", background=[("disabled", "#90addb"), ("active", "#0b469d")],
              foreground=[("disabled", "#ffffff")])
        s.configure("TCheckbutton", indicatorsize=self.px(16))
        s.configure("TEntry", padding=self.px(5))
        s.configure("Treeview", background="white", fieldbackground="white",
                    rowheight=self.px(42), bordercolor="#d3dcea", font=self.font)
        s.configure("Treeview.Heading", font=self.bold_font,
                    padding=(self.px(6), self.px(7)), foreground=MUTED, background="#edf1f6")
        s.map("Treeview", background=[("selected", "#daeaff")],
              foreground=[("selected", "#123e76")])

    def layout(self):
        main = ttk.Frame(self, padding=self.px(18))
        main.pack(fill="both", expand=True)
        top = ttk.Frame(main)
        top.pack(fill="x")
        ttk.Label(top, image=self.logo).pack(side="left")
        ttk.Label(top, text="NFC Workflows", style="Brand.TLabel").pack(side="left", padx=10)
        self.smaller = ttk.Button(top, text="A−", command=lambda: self.resize_text(self.zoom - 10))
        self.larger = ttk.Button(top, text="A+", command=lambda: self.resize_text(self.zoom + 10))
        self.larger.pack(side="right")
        self.smaller.pack(side="right", padx=self.px(4))
        self.radio_off = False
        self.retry = ttk.Button(top, text="Retry", command=self.retry_reader)
        self.chip = ttk.Label(top, textvariable=self.status, style="Bold.TLabel")
        self.chip.pack(side="right", padx=8)
        ttk.Separator(main).pack(fill="x", pady=self.px(12))

        bottom = ttk.Frame(main)
        bottom.pack(side="bottom", fill="x")
        ttk.Checkbutton(bottom, variable=self.login, text="Start at login",
                        command=self.toggle_login).pack(side="left")
        ttk.Button(bottom, text="Quit", command=self.close).pack(side="right")
        ttk.Button(bottom, text="Hide", command=self.hide).pack(side="right", padx=(0, 6))
        self.pause_button = ttk.Button(bottom, command=self.toggle_pause)
        self.pause_button.pack(side="right", padx=(0, 6))
        ttk.Separator(main).pack(side="bottom", fill="x", pady=self.px(10))
        self.hint = ttk.Label(main, textvariable=self.info, style="Muted.TLabel", justify="left")
        self.hint.pack(side="bottom", anchor="w", pady=(8, 0))
        self.resize_text(self.zoom)
        self.body = ttk.Frame(main)
        self.body.pack(fill="both", expand=True)

    def start_indicator(self):
        try:
            from indicator import Indicator
            self.indicator = Indicator(self.post)
        except (ImportError, ValueError, desktop.GLib.Error):
            # Desktops without panel support can still reopen via Applications.
            return
        self.update_indicator()

    def update_indicator(self):
        if self.indicator:
            status = "Editing" if self.editor else self.status.get().removeprefix("●  ")
            self.indicator.update(status, self.paused, bool(self.workflows), bool(self.editor))

    def panel_action(self, action):
        if action == "show":
            self.show()
        elif self.editor or self.confirming:
            return
        elif action == "pause" and self.workflows:
            self.toggle_pause()
        elif action == "quit":
            self.close()
            return True
        return False

    def reader_state(self, text, color):
        self.status.set("●  " + text)
        self.chip.configure(foreground=color)
        self.update_indicator()

    def toggle_login(self):
        try:
            desktop.set_login(self.login.get())
        except (OSError, ValueError) as exc:
            self.login.set(desktop.login_entry().exists())
            messagebox.showerror("Login setting", str(exc), parent=self)
            return
        self.info.set("Saved workflows start at sign-in."
                      if self.login.get() else "Start NFC Workflows manually after sign-in.")

    def hide(self):
        if self.editor:
            self.iconify()
        else:
            self.withdraw()

    def reopen(self, *_):
        try:
            conn, _ = self.instance.accept()
        except BlockingIOError:
            return
        conn.close()
        self.show()

    def show(self):
        self.deiconify()
        self.lift()
        self.focus_force()

    def selected(self):
        rows = self.table.selection()
        return self.workflows.get(rows[0]) if rows else None

    def phone_setup(self):
        if self.busy or self.editor or self.confirming:
            return
        self.confirming = True
        try:
            self.phone_instructions()
        finally:
            self.confirming = False
            self.ignore_before = now()

    def phone_instructions(self):
        from nfc_launcher import phone_reader_current

        if not phone_reader_current():
            messagebox.showinfo("Update the reader",
                "Quit NFC Workflows and run this once in Terminal, then reopen the app. "
                "Your card pairings will stay saved.\n\n"
                f"sudo /usr/bin/python3 -I -S {desktop.BASE / 'reader_setup.py'}", parent=self)
            return
        if messagebox.askokcancel("Pair an Android shortcut",
                "For background taps, open NFC Bro → Emulate. Select Text, enter work, "
                "tap Save payload, enable Broadcast as an NDEF tag, then press Home.\n\n"
                "For MaxSoft, choose Text and keep Emulate open.\n\n"
                "Click OK. Tap the unlocked phone twice, lifting for three seconds between taps. "
                "Anyone with the same text can trigger this shortcut.",
                parent=self):
            self.edit(android=True)

    def dashboard(self, select=None):
        self.ignore_before = now()
        for widget in self.body.winfo_children():
            widget.destroy()
        if self.editor and not self.retry.winfo_manager():
            self.info.set("Tap a paired card or phone to run it." if self.workflows else "Choose Add card to get started.")
        self.editor = None
        self.update_minimum()
        self.update_indicator()
        self.pause_button.configure(text="Resume" if self.paused else "Pause",
                                    state="normal" if self.workflows else "disabled")
        head = ttk.Frame(self.body)
        head.pack(fill="x", pady=(0, self.px(10)))
        ttk.Label(head, text="Workflows", style="Title.TLabel").pack(side="left")
        phone = ttk.Button(head, text="Android setup", command=self.phone_setup)
        phone.pack(side="right", padx=self.px(5))
        if not self.workflows:
            box = ttk.Frame(self.body, style="Band.TFrame", padding=18)
            box.pack(fill="both", expand=True)
            center = ttk.Frame(box, style="Band.TFrame")
            center.place(relx=0.5, rely=0.5, anchor="center")
            ttk.Label(center, text="Make a card your shortcut", style="Band.TLabel",
                      font=self.title_font).pack()
            ttk.Label(center, text="Pair a card with two taps. Choose the apps, folders and\n"
                                   "websites to open when you tap it again.",
                      style="Band.TLabel", justify="center").pack(pady=self.px(12))
            self.add = ttk.Button(center, text="Pair first card", style="Primary.TButton",
                                  command=self.edit)
            self.add.pack()
            return

        self.add = ttk.Button(head, text="+  Add card", style="Primary.TButton", command=self.edit)
        self.add.pack(side="right")
        listing = ttk.Frame(self.body)
        listing.pack(fill="both", expand=True)
        self.table = ttk.Treeview(listing, columns=("name", "steps", "status"),
                                  show="headings", selectmode="browse", height=5)
        for field, caption, width in (("name", "Workflow", 210), ("steps", "Actions", 290),
                                      ("status", "Card", 145)):
            self.table.heading(field, text=caption, anchor="w")
            self.table.column(field, width=self.px(width), stretch=field != "status")
        scroll = ttk.Scrollbar(listing, command=self.table.yview)
        scroll.pack(side="right", fill="y")
        self.table.configure(yscrollcommand=scroll.set)
        self.table.pack(fill="both", expand=True)
        for flow in self.workflows.values():
            preview = " → ".join(KINDS[step.kind] for step in flow.steps[:3])
            if len(flow.steps) > 3:
                preview += f" +{len(flow.steps) - 3}"
            self.table.insert("", "end", iid=flow.card,
                              values=(flow.name, preview, "Enabled" if flow.enabled else "Disabled"))
        actions = ttk.Frame(self.body)
        actions.pack(fill="x", pady=(self.px(10), 0))
        self.run_button = ttk.Button(actions, text="Run now", command=self.manual)
        self.run_button.pack(side="left")
        ttk.Button(actions, text="Edit", command=self.edit_selected).pack(side="left", padx=6)
        self.enable = ttk.Button(actions, command=self.toggle_enabled)
        self.enable.pack(side="left")
        ttk.Button(actions, text="Delete", command=self.delete).pack(side="right")
        self.table.bind("<<TreeviewSelect>>", self.update_selection)
        self.table.bind("<Double-1>", lambda _: self.edit_selected())
        self.table.bind("<Return>", lambda _: self.edit_selected())
        card = select if select in self.workflows else next(iter(self.workflows))
        self.table.selection_set(card)
        self.table.see(card)
        self.update_selection()

    def update_selection(self, *_):
        if self.editor or not self.workflows:
            return
        workflow = self.selected()
        if workflow:
            self.enable.configure(text="Disable" if workflow.enabled else "Enable")
            self.run_button.configure(state="normal" if workflow.enabled and not self.busy
                                      and not self.paused else "disabled")

    def edit_selected(self):
        if self.selected():
            self.edit(self.selected())

    def edit(self, workflow=None, *, android=False):
        if self.editor or self.busy:
            return
        self.ignore_before = now()
        for widget in self.body.winfo_children():
            widget.destroy()
        self.pause_button.configure(state="disabled")
        self.editor = Editor(self, workflow, android=android)
        self.editor.pack(fill="both", expand=True)
        self.update_minimum()
        self.update_indicator()
        if self.retry.winfo_manager() and not self.editor.card:
            self.editor.prompt.configure(text=f"Click {self.retry.cget('text')} to continue.")
        elif not self.retry.winfo_manager():
            self.info.set("Taps cannot launch actions while this editor is open.")

    def save(self, workflow, original):
        try:
            self.store.save(workflow, original=original.card if original else None)
        except (ValueError, sqlite3.Error) as exc:
            messagebox.showerror("Cannot save workflow", str(exc), parent=self)
            return
        self.workflows = self.store.all()
        self.dashboard(workflow.card)
        self.info.set(f"Saved “{workflow.name}”. Lift away before tapping again."
                      if workflow.enabled else f"Disabled “{workflow.name}”.")
        if self.paused:
            self.info.set("Saved. Resume workflows to enable tap actions.")
        elif workflow.enabled and not self.monitor and not self.retry.winfo_manager():
            self.start_monitor()

    def toggle_enabled(self):
        workflow = self.selected()
        if workflow and not self.busy:
            self.save(replace(workflow, enabled=not workflow.enabled), workflow)

    def delete(self):
        workflow = self.selected()
        if self.busy or not workflow:
            return
        self.confirming = True
        try:
            confirmed = messagebox.askyesno(
                "Remove assignment", f'Delete “{workflow.name}” and unlink its card?',
                parent=self, default="no")
        finally:
            self.confirming = False
            self.ignore_before = now()
        if confirmed:
            self.store.remove(workflow.card)
            self.workflows = self.store.all()
            if not self.workflows:
                self.stop_monitor()
                self.store.set_paused(False)
                self.paused = False
                self.reader_state("Ready to pair", MUTED)
            self.dashboard()
            self.info.set("Workflow deleted. Nothing was changed on the card.")

    def toggle_pause(self):
        self.store.set_paused(not self.paused)
        self.paused = self.store.paused
        self.ignore_before = now()
        if self.paused:
            self.cancel.set()
            self.reader_state("Paused", AMBER)
            self.info.set("All workflows paused. Taps will be ignored.")
        else:
            self.info.set("Resumed. Lift any card already on the reader before tapping.")
            if self.ready:
                self.reader_state("Listening", GREEN)
            else:
                self.start_monitor()
        self.pause_button.configure(text="Resume" if self.paused else "Pause")
        self.update_selection()

    def post(self, kind, value, generation=None):
        self.events.put((kind, value, generation, now()))
        try:
            self.signal.send(b"x")
        except OSError:
            pass  # Tk was already signalled or the window closed.

    def retry_reader(self):
        if self.radio_off:
            issue = radio_issue(enable=True)
            if issue:
                self.reader_error(issue)
                return
        self.start_monitor()

    def start_monitor(self):
        if self.monitor:
            return
        self.retry.pack_forget()
        self.radio_off = False
        issue = radio_issue()
        if issue:
            self.reader_error(issue)
            return
        self.reader_state("Starting reader…", BLUE)
        self.generation += 1
        generation = self.generation
        self.monitor = TagMonitor(
            lambda event, info: self.post(event, info, generation),
            lambda error: self.post("error", error, generation), key=self.store.key)
        self.monitor.start()

    def stop_monitor(self):
        self.generation += 1
        for job in (self.arm_job, self.lift_job):
            if job is not None:
                self.after_cancel(job)
        self.arm_job = self.lift_job = None
        self.ready = False
        self.gate = TapGate()
        if self.monitor:
            self.monitor.stop()
            self.monitor = None

    def reader_error(self, message):
        self.stop_monitor()
        self.radio_off = message == RADIO_OFF
        self.reader_state("NFC off" if self.radio_off else "Reader offline", AMBER)
        self.retry.configure(text="Turn on NFC" if self.radio_off else "Retry")
        self.retry.pack(side="right", before=self.chip)
        self.info.set(message)
        if self.editor and not self.editor.card:
            self.editor.prompt.configure(text=f"Click {self.retry.cget('text')} to continue.")
        self.show()

    def receive(self, *_):
        self.source.recv(4096)
        while not self.events.empty():
            event, value, generation, stamp = self.events.get_nowait()
            if generation is not None and generation != self.generation:
                continue
            if event == "panel":
                if self.panel_action(value):
                    return
            elif event == "done":
                self.busy = False
                self.ignore_before = stamp
                self.info.set(value)
                self.update_selection()
            elif event == "error":
                self.reader_error(value)
            elif event == "ready":
                self.gate.ready(stamp)
                self.reader_state("Checking reader…", BLUE)
                if self.arm_job is not None:
                    self.after_cancel(self.arm_job)
                self.arm_job = self.after(1050, lambda g=generation: self.arm(g))
            elif event == "lost":
                self.gate.lost(stamp)
                if self.editor:
                    if self.lift_job is not None:
                        self.after_cancel(self.lift_job)
                    self.lift_job = self.after(680, self.confirm_release)
            elif event in ("sample", "phone"):
                self.on_card(value, stamp, phone=event == "phone")

    def arm(self, generation):
        if self.ready or generation != self.generation or not self.monitor:
            return
        self.ready = True
        self.reader_state("Paused" if self.paused else "Listening", AMBER if self.paused else GREEN)
        if self.editor:
            self.info.set("Taps cannot launch actions while this editor is open.")
            self.editor.help_pair()
        elif self.gate.held:
            self.info.set("Lift away from the reader, then tap again.")
        else:
            self.info.set("Tap a paired card or phone to run it. Hide keeps the reader active.")

    def confirm_release(self):
        if self.editor and self.gate.held is None:
            self.editor.lift()

    def on_card(self, label, stamp, *, phone=False):
        if not self.gate.present(label, stamp):
            if self.editor and not self.editor.card:
                self.editor.prompt.configure(text="Lift away. Wait before tapping again.")
            return
        if not self.ready or self.confirming or stamp < self.ignore_before or now() - stamp > 2:
            return
        if self.editor:
            self.editor.tap(label, phone=phone)
            return
        if self.paused:
            return
        if not is_card(label):
            self.info.set(UNSUPPORTED.get(label, "Unsupported card."))
        elif label not in self.workflows:
            self.info.set("Unassigned tap. Choose Add card or Android setup to pair it.")
        else:
            self.run(self.workflows[label])

    def manual(self):
        if self.selected():
            self.run(self.selected())

    def run(self, workflow):
        if self.busy:
            self.info.set("Another workflow is running. Lift away and tap again.")
            return
        if self.paused or self.editor or not workflow.enabled:
            self.info.set("This workflow is paused or disabled.")
            return
        self.busy = True
        self.update_selection()
        self.info.set(f"Running “{workflow.name}”…")
        self.cancel = threading.Event()
        cancel = self.cancel

        def worker():
            try:
                result = desktop.execute(workflow, cancel)
            except Exception:
                result = "Could not run. Check the desktop session and saved actions."
            self.post("done", f"{datetime.now():%H:%M:%S}   ·   {workflow.name}   ·   {result}")

        threading.Thread(target=worker, daemon=True, name="Workflow runner").start()

    def close(self):
        self.cancel.set()
        if self.indicator:
            self.indicator.close()
            self.indicator = None
        self.stop_monitor()
        if self.instance:
            self.tk.deletefilehandler(self.instance)
            self.instance.close()
        self.tk.deletefilehandler(self.source)
        self.source.close()
        self.signal.close()
        self.store.close()
        self.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--install", action="store_true", help="Create per-user menu and login entries")
    options.add_argument("--login", action="store_true", help="Start hidden at desktop login")
    args = parser.parse_args()
    if args.install:
        desktop.install()
        return
    instance = instance_socket()
    if instance is None:
        return
    try:
        store = Store()
        if args.login and (store.paused or not any(w.enabled for w in store.all().values())):
            store.close()
            instance.close()
            return
        window = Window(store, instance, args.login)
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        messagebox.showerror("NFC Workflows", f"Could not load saved workflows. {exc}")
        return
    window.start_indicator()
    window.mainloop()


if __name__ == "__main__":
    main()
