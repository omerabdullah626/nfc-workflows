"""Open the desktop folder chooser with the Tk window as its parent."""

import os
from pathlib import Path
import secrets
import tkinter as tk
from tkinter import filedialog

from gi.repository import Gio, GLib

PORTAL = "org.freedesktop.portal.Desktop"
OBJECT = "/org/freedesktop/portal/desktop"
REQUEST = "org.freedesktop.portal.Request"


def local_folder(response):
    code, data = response
    if code:
        return None
    uris = data.get("uris", [])
    if len(uris) != 1:
        raise ValueError("Choose one local folder.")
    path = Gio.File.new_for_uri(uris[0]).get_path()
    if not path or not Path(path).is_dir():
        raise ValueError("Choose a folder available on this computer.")
    return path


def choose_folder(window, current):
    try:
        return portal_folder(window, current)
    except GLib.Error:
        return filedialog.askdirectory(parent=window, title="Choose a folder",
                                       mustexist=True, initialdir=current or None)


def portal_folder(window, current):
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    token = "nfc" + secrets.token_hex(12)
    options = {"directory": GLib.Variant("b", True), "modal": GLib.Variant("b", True),
               "handle_token": GLib.Variant("s", token)}
    if current and Path(current).is_dir():
        options["current_folder"] = GLib.Variant("ay", os.fsencode(current) + b"\0")
    parent = f"x11:{int(window.frame(), 16):x}"
    done = tk.BooleanVar(window)
    response = None

    def receive(connection, sender, path, interface, signal, params):
        nonlocal response
        if path == request:
            response = params.unpack()
            done.set(True)

    # Subscribe before OpenFile so even an immediate cancel is received.
    # Deliver callbacks on Tk's thread, separate from the panel's GLib loop.
    context = GLib.MainContext.new()
    context.push_thread_default()
    try:
        subscription = bus.signal_subscribe(
            PORTAL, REQUEST, "Response", None, None, Gio.DBusSignalFlags.NONE, receive)
    finally:
        context.pop_thread_default()

    def dispatch():
        while context.pending():
            context.iteration(False)
        if response is None:
            window.after(50, dispatch)

    request = None
    try:
        request, = bus.call_sync(
            PORTAL, OBJECT, "org.freedesktop.portal.FileChooser", "OpenFile",
            GLib.Variant("(ssa{sv})", (parent, "Choose a folder", options)),
            GLib.VariantType("(o)"), Gio.DBusCallFlags.NONE, 3000, None).unpack()
        window.after(0, dispatch)
        window.wait_variable(done)
    finally:
        bus.signal_unsubscribe(subscription)
        if request and response is None:
            bus.call(PORTAL, request, REQUEST, "Close", None, None,
                     Gio.DBusCallFlags.NONE, 1000, None, None)
    return local_folder(response)
