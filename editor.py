"""Local, pick-from-a-list workflow editor. No shell or card-supplied actions."""

import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

import desktop
from folder_picker import choose_folder
from workflows import KINDS, MAX_STEPS, UNSUPPORTED, Pairing, Step, Workflow, is_card


class AppChooser(tk.Toplevel):
    def __init__(self, owner, apps):
        super().__init__(owner)
        self.withdraw()
        self.title("Choose an application")
        self.transient(owner)
        self.choice = None
        body = ttk.Frame(self, padding=18)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Search installed applications").pack(anchor="w")
        query = tk.StringVar()
        entry = ttk.Entry(body, textvariable=query, font=owner.font, width=38)
        entry.pack(fill="x", pady=(6, 10))
        listing = tk.Listbox(body, font=owner.font, height=10, bd=0, exportselection=False,
                             selectbackground="#dbeafe", selectforeground="#142745",
                             activestyle="none", highlightthickness=1)
        listing.pack(fill="both", expand=True)
        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(14, 0))
        matches = []

        def search(*_):
            text = query.get().casefold()
            matches[:] = sorted((name, app_id) for app_id, name in apps.items()
                                if text in name.casefold() or text in app_id.casefold())
            listing.delete(0, "end")
            for name, ident in matches:
                listing.insert("end", f"  {name}    ·    {ident}")
            if matches:
                listing.selection_set(0)

        def choose(*_):
            if listing.curselection():
                self.choice = matches[listing.curselection()[0]][1]
                self.destroy()

        ttk.Button(buttons, text="Choose", command=choose, style="Primary.TButton").pack(side="right")
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right", padx=8)
        listing.bind("<Double-1>", choose)
        self.bind("<Return>", choose)
        self.bind("<Escape>", lambda _: self.destroy())
        query.trace_add("write", search)
        search()
        self.deiconify()
        self.grab_set()
        entry.focus_set()
        self.wait_window()


class Editor(ttk.Frame):
    def __init__(self, owner, original=None, *, android=False):
        super().__init__(owner.body)
        self.owner = owner
        self.android = android
        self.original = original
        self.pairing = None
        self.card = original.card if original else None
        self.steps = list(original.steps) if original else []
        self.name = tk.StringVar(value=original.name if original else "")
        self.enabled = tk.BooleanVar(value=original.enabled if original else True)
        self.apps = desktop.installed_apps()
        self.columnconfigure(0, weight=1)
        self.rowconfigure(5, weight=1)
        heading = "Edit workflow" if original else "New workflow"
        if android:
            heading = "Pair Android phone"
        ttk.Label(self, text=heading, style="Title.TLabel").grid(row=0, sticky="w")
        gap = owner.px(4)
        form = ttk.Frame(self)
        form.grid(row=1, sticky="ew", pady=gap)
        ttk.Label(form, text="Name", style="Bold.TLabel").pack(side="left")
        self.entry = ttk.Entry(form, textvariable=self.name, font=owner.font, width=22)
        self.entry.pack(side="left", expand=True, fill="x", padx=12)
        ttk.Checkbutton(form, text="Enabled", variable=self.enabled).pack(side="right")

        band = ttk.Frame(self, style="Band.TFrame", padding=gap)
        band.grid(row=2, sticky="ew", pady=(0, gap))
        self.bind_button = ttk.Button(band, text="Change card", command=self.begin_pair)
        self.bind_button.pack(side="right", padx=(8, 0))
        self.prompt = ttk.Label(band, text="Trigger linked. Tap actions are paused during editing.",
                                style="Band.TLabel", wraplength=owner.prompt_width)
        self.prompt.pack(side="left", fill="x", expand=True)
        ttk.Label(self, text="Actions in order", style="Bold.TLabel").grid(row=3, sticky="w")
        add = ttk.Frame(self)
        add.grid(row=4, sticky="ew", pady=gap)
        for kind, label in KINDS.items():
            ttk.Button(add, text="+ " + label, command=lambda k=kind: self.pick(k)).pack(
                side="left", padx=(0, 6))

        listing = ttk.Frame(self)
        listing.grid(row=5, sticky="nsew")
        self.table = ttk.Treeview(listing, columns=("number", "kind", "target"),
                                  show="headings", selectmode="browse", height=3)
        for key, text, width in (("number", "#", 40), ("kind", "Action", 186),
                                 ("target", "Destination or message", 340)):
            self.table.heading(key, text=text, anchor="w")
            self.table.column(key, width=owner.px(width), stretch=key == "target")
        bar = ttk.Scrollbar(listing, command=self.table.yview)
        self.table.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.table.pack(fill="both", expand=True)
        self.table.bind("<Double-1>", lambda _: self.modify())
        self.table.bind("<<TreeviewSelect>>", self.selection_changed)
        commands = ttk.Frame(self)
        commands.grid(row=6, sticky="ew", pady=gap)
        self.tools = []
        for label, function in (("Move up", lambda: self.move(-1)),
                                ("Move down", lambda: self.move(1)),
                                ("Change", self.modify), ("Remove", self.remove)):
            button = ttk.Button(commands, text=label, command=function)
            button.pack(side="left", padx=(0, 6))
            self.tools.append(button)
        footer = ttk.Frame(self)
        footer.grid(row=7, sticky="ew")
        ttk.Button(footer, text="Save workflow", style="Primary.TButton",
                   command=self.save).pack(side="right")
        ttk.Button(footer, text="Cancel", command=owner.dashboard).pack(side="right", padx=8)
        ttk.Label(footer, text="For shortcuts only.", style="Muted.TLabel").pack(side="left")
        self.refresh()
        if not original:
            self.begin_pair()
        self.entry.focus_set()

    def begin_pair(self):
        self.card = None
        self.pairing = Pairing()
        self.bind_button.configure(text="Pair again")
        self.owner.start_monitor()
        self.help_pair()

    def help_pair(self):
        if not self.pairing or self.card:
            return
        if not self.owner.ready:
            msg = "Waiting for the reader. Approve the system prompt if shown."
        elif self.owner.gate.held is not None:
            msg = "Lift away and wait for the tap prompt."
        elif self.pairing.first:
            msg = "Tap 2 of 2   ·   Repeat the same tap."
        elif self.android:
            msg = "Tap 1 of 2   ·   Tap the unlocked phone with Text emulation enabled."
        else:
            msg = "Tap 1 of 2   ·   Present your card."
        self.prompt.configure(text=msg)

    def tap(self, label, *, phone=False):
        if self.pairing and not self.card:
            if self.android and label in UNSUPPORTED:
                self.prompt.configure(text=UNSUPPORTED[label])
                return
            if self.android and is_card(label) and not phone:
                self.prompt.configure(text="Card ignored. Tap your phone with Text emulation enabled.")
                return
            assigned = self.owner.workflows.copy()
            if self.original:
                assigned.pop(self.original.card, None)
            message = self.pairing.tap(label, assigned)
            self.card = self.pairing.card
            if self.android and self.card:
                message = "Phone paired. Save to apply your changes."
            self.prompt.configure(text=message)

    def lift(self):
        if self.pairing and not self.card:
            self.pairing.lift()
            if self.pairing.first or self.prompt.cget("text").startswith("Lift away"):
                self.help_pair()

    def refresh(self, position=0):
        self.table.delete(*self.table.get_children())
        for i, step in enumerate(self.steps):
            target = self.apps.get(step.target, step.target) if step.kind == "app" else step.target
            self.table.insert("", "end", iid=str(i), values=(i + 1, KINDS[step.kind], target))
        if self.steps:
            row = str(min(position, len(self.steps) - 1))
            self.table.selection_set(row)
            self.table.see(row)
        self.selection_changed()

    def selection_changed(self, *_):
        sel = self.table.selection()
        i = int(sel[0]) if sel else -1
        for button, ok in zip(self.tools, (i > 0, 0 <= i < len(self.steps)-1, i >= 0, i >= 0)):
            button.configure(state="normal" if ok else "disabled")

    def pick(self, kind, index=None):
        if index is None and len(self.steps) >= MAX_STEPS:
            messagebox.showinfo("Action limit", f"Use up to {MAX_STEPS} steps.", parent=self)
            return
        current = "" if index is None else self.steps[index].target
        if kind == "app":
            self.apps = desktop.installed_apps()
            value = AppChooser(self.owner, self.apps).choice
        elif kind == "folder":
            try:
                value = choose_folder(self.owner, current)
            except ValueError as exc:
                messagebox.showerror("Choose a folder", str(exc), parent=self)
                return
            if self.owner.editor is not self:
                return
        else:
            question = "HTTPS address" if kind == "web" else "Message to show on your desktop"
            default = "https://" if kind == "web" else "Card recognized"
            value = simpledialog.askstring(KINDS[kind], question, parent=self,
                                           initialvalue=current or default)
        if not value:
            return
        step = Step(kind, value.strip())
        try:
            step.validate()
        except ValueError as exc:
            messagebox.showerror("Check the action", str(exc), parent=self)
            return
        if index is None:
            index = len(self.steps)
            self.steps.append(step)
        else:
            self.steps[index] = step
        self.refresh(index)

    def modify(self):
        if self.table.selection():
            index = int(self.table.selection()[0])
            self.pick(self.steps[index].kind, index)

    def move(self, delta):
        if self.table.selection():
            index = int(self.table.selection()[0])
            dest = index + delta
            if 0 <= dest < len(self.steps):
                self.steps.insert(dest, self.steps.pop(index))
                self.refresh(dest)

    def remove(self):
        if self.table.selection():
            index = int(self.table.selection()[0])
            self.steps.pop(index)
            self.refresh(index)

    def save(self):
        workflow = Workflow(self.card, self.name.get().strip(), tuple(self.steps), self.enabled.get())
        self.owner.save(workflow, self.original)
