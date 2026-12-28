"""StatusNotifierItem for the desktop panel. Only the Tk thread handles actions."""

import threading

import gi
from gi.repository import Gio, GLib

from desktop import ICON

WATCHER = "org.kde.StatusNotifierWatcher"
ITEM = "/StatusNotifierItem"
MENU = "/NfcWorkflowsMenu"
PROPERTIES = {
    "Category": ("s", "ApplicationStatus"),
    "Id": ("s", "nfc-workflows"),
    "Title": ("s", "NFC Workflows"),
    "IconName": ("s", str(ICON)),
    "Status": ("s", "Active"),
    "Menu": ("o", MENU),
    "ItemIsMenu": ("b", True),
}
INTERFACE = Gio.DBusNodeInfo.new_for_xml(
    '<node><interface name="org.kde.StatusNotifierItem">'
    + "".join(f'<property name="{name}" type="{kind}" access="read"/>'
              for name, (kind, _) in PROPERTIES.items())
    + "".join(f'<method name="{method}"><arg type="i"/><arg type="i"/></method>'
              for method in ("Activate", "SecondaryActivate", "ContextMenu"))
    + '</interface></node>'
).interfaces[0]


class Indicator:
    def __init__(self, post):
        gi.require_version("Dbusmenu", "0.4")
        from gi.repository import Dbusmenu

        self.post = post
        self.loop = GLib.MainLoop()
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.menu = Dbusmenu.Server.new(MENU)
        root = Dbusmenu.Menuitem.new()

        def add(label, action=None):
            item = Dbusmenu.Menuitem.new()
            item.property_set("label", label)
            if action:
                item.connect("item-activated", lambda *_: post("panel", action))
            else:
                item.property_set_bool("enabled", False)
            root.child_append(item)
            return item

        self.state = add("NFC Workflows")
        add("Open NFC Workflows", "show")
        self.pause = add("Pause workflows", "pause")
        self.quit = add("Quit", "quit")
        self.menu.set_root(root)
        self.registration = self.bus.register_object(ITEM, INTERFACE, self.activate,
                                                     self.property_value, None)
        self.watch = Gio.bus_watch_name_on_connection(
            self.bus, WATCHER, Gio.BusNameWatcherFlags.NONE, self.register, None)
        # GLib blocks on D-Bus. Tk gets commands via its existing wakeup socket.
        self.thread = threading.Thread(target=self.loop.run, name="Panel", daemon=True)
        self.thread.start()

    def register(self, connection, name, owner):
        # The panel may appear after login or restart while the app is hidden.
        connection.call(owner, "/StatusNotifierWatcher", WATCHER, "RegisterStatusNotifierItem",
                        GLib.Variant("(s)", (ITEM,)), None, Gio.DBusCallFlags.NONE,
                        5000, None, None)

    def property_value(self, connection, sender, path, interface, name):
        return GLib.Variant(*PROPERTIES[name])

    def activate(self, connection, sender, path, interface, method, params, invocation):
        self.post("panel", "show")
        invocation.return_value(None)

    def update(self, status, paused, can_pause, editing):
        def refresh():
            self.state.property_set("label", "NFC Workflows · " + status)
            self.pause.property_set("label", "Resume workflows" if paused else "Pause workflows")
            self.pause.property_set_bool("enabled", can_pause and not editing)
            self.quit.property_set_bool("enabled", not editing)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(refresh)

    def close(self):
        Gio.bus_unwatch_name(self.watch)
        self.bus.unregister_object(self.registration)
        GLib.idle_add(self.loop.quit)
        self.thread.join(timeout=1)
