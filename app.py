"""Guided, identity-only NFC experiment. No persistent identifiers or actions."""

from pathlib import Path
import queue
import socket
import tkinter as tk
from tkinter import ttk

from nfc_launcher import PkexecTagMonitor


ITEMS = ("Transit card", "Android phone")
COUNT = 5
UNUSABLE = {
    "ambiguous": "Multiple targets • try one at a time",
    "random": "Random ID reported",
    "nonunique": "Non-unique ID format",
    "missing": "No supported public ID",
}


def summary(samples):
    if not samples:
        return "No taps recorded"
    for reason, description in UNUSABLE.items():
        if reason in samples:
            return description
    distinct = len(set(samples))
    if distinct > 1:
        return f"Changing • {distinct} different IDs"
    return "Consistent in this test" if len(samples) == COUNT else "Same so far"


def overlap(groups):
    a, b = groups
    return bool(set(a).intersection(b).difference(UNUSABLE))


class Experiment:
    def __init__(self):
        self.samples = [[], []]
        self.item = 0
        self.present = False

    def observe(self, label):
        if self.present:
            return
        self.present = True
        samples = self.samples[self.item]
        if len(samples) < COUNT:
            samples.append(label)


class Window(tk.Tk):
    def __init__(self):
        super().__init__(className="nfc-workflows")
        self.title("NFC Workflows • Identity test")
        self.minsize(580, 340)
        self.logo = tk.PhotoImage(file=str(Path(__file__).parent / "assets/nfc-signal-header.png"))
        self.iconphoto(True, self.logo)
        self.test = Experiment()
        self.ready = False
        self.events = queue.SimpleQueue()
        self.source, self.signal = socket.socketpair()
        self.signal.setblocking(False)
        self.tk.createfilehandler(self.source, tk.READABLE, self.receive)
        self.protocol("WM_DELETE_WINDOW", self.close)
        frame = ttk.Frame(self, padding=24)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Can your everyday items trigger a workflow?", wraplength=500,
                  font=("Sans", 14, "bold")).pack(anchor="w")
        ttk.Label(frame, text="Compare five separate taps. Keep other NFC items away.", wraplength=500).pack(
            anchor="w", pady=(4, 20))
        self.rows = []
        for name in ITEMS:
            row = ttk.Frame(frame, padding=(0, 7))
            row.pack(fill="x")
            ttk.Label(row, text=name, width=16).pack(side="left")
            result = ttk.Label(row, wraplength=345)
            result.pack(side="left")
            self.rows.append(result)
        self.prompt = ttk.Label(frame, wraplength=480, justify="left",
                                font=("Sans", 11, "bold"), foreground="#1658a5")
        self.prompt.pack(fill="x", pady=(18, 12))
        self.next = ttk.Button(frame, command=self.advance)
        self.next.pack(anchor="w")
        ttk.Label(frame, text="No card files read. No IDs saved. No workflows run.", wraplength=500).pack(
            anchor="w", pady=(18, 0))
        self.monitor = PkexecTagMonitor(self.post, lambda message: self.post("error", message))
        self.render()
        self.monitor.start()

    def post(self, event, info):
        self.events.put((event, info))
        try:
            self.signal.send(b"x")
        except OSError:
            pass  # Already signalled or the window closed.

    def receive(self, _fd, _mask):
        self.source.recv(4096)
        while not self.events.empty():
            event, info = self.events.get_nowait()
            if event == "error":
                self.prompt.configure(text=info + " Check NFC is on and close other reader apps.")
                self.next.configure(text="Close", command=self.close, state="normal")
                return
            if event == "ready":
                self.ready = True
            elif event == "sample":
                self.test.observe(info)
            elif event == "lost":
                self.test.present = False
            self.render()

    def render(self):
        for row, group in zip(self.rows, self.test.samples):
            row.configure(text=f"{len(group)} / {COUNT}     {summary(group)}")
        index = self.test.item
        count = len(self.test.samples[index])
        if not self.ready:
            message = "Waiting for reader authorization…"
        elif self.test.present:
            message = "Lift the item completely. Wait for the next prompt."
        elif count == COUNT:
            message = "Complete. Report the two summary lines." if index else "Card done. Continue to the phone."
        else:
            note = " Unlock it and turn on NFC." if index else ""
            message = f"Tap {ITEMS[index].lower()} • {count + 1} of {COUNT}.{note}"
        if overlap(self.test.samples):
            message += " Both items shared an ID. Do not use them as separate triggers."
        self.prompt.configure(text=message)
        action = ("Finish" if index else "Test phone") if count == COUNT else (
            "Finish early" if index else "Skip to phone")
        self.next.configure(text=action, state="normal" if self.ready and not self.test.present else "disabled")

    def advance(self):
        if self.test.item:
            self.monitor.stop()
            self.prompt.configure(text="Reader stopped. Report the summaries above." +
                                  (" The two items shared an ID." if overlap(self.test.samples) else ""))
            self.next.configure(text="Close", command=self.close)
        else:
            self.test.item = 1
            self.render()

    def close(self):
        self.monitor.stop()
        self.tk.deletefilehandler(self.source)
        self.source.close()
        self.signal.close()
        self.destroy()


if __name__ == "__main__":
    Window().mainloop()
