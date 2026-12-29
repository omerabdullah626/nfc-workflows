"""Ubuntu desktop integration. All actions run in the normal user's session."""

import html
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

try:
    gi.require_version("GioUnix", "2.0")
    from gi.repository import GioUnix
    DesktopInfo = GioUnix.DesktopAppInfo
except (ValueError, ImportError):
    DesktopInfo = Gio.DesktopAppInfo

BASE = Path(__file__).resolve().parent
ICON = BASE / "assets/nfc-signal.png"
APP_ID = "nfc-workflows.desktop"


def installed_apps():
    """List visible desktop launchers only, excluding ourselves."""
    return {app.get_id(): app.get_display_name() for app in Gio.AppInfo.get_all()
            if app.get_id() and app.get_id() != APP_ID and app.should_show()}


def session_active():
    """Require an active, unlocked login and a matching desktop screensaver check."""
    try:
        system = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        props = system.call_sync(
            "org.freedesktop.login1", "/org/freedesktop/login1/session/auto",
            "org.freedesktop.DBus.Properties", "GetAll",
            GLib.Variant("(s)", ("org.freedesktop.login1.Session",)),
            GLib.VariantType("(a{sv})"), Gio.DBusCallFlags.NONE, 1200, None
        ).unpack()[0]
        if props.get("Active") is not True or props.get("LockedHint") is not False:
            return False
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        for service, path in (("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver"),
                              ("org.freedesktop.ScreenSaver", "/ScreenSaver")):
            try:
                active, = bus.call_sync(
                    service, path, service, "GetActive", None, GLib.VariantType("(b)"),
                    Gio.DBusCallFlags.NO_AUTO_START, 1200, None).unpack()
                return not active
            except GLib.Error:
                continue
    except GLib.Error:
        pass
    return False


def notify(title, body):
    subprocess.run(["/usr/bin/notify-send", "--app-name=NFC Workflows",
                    "--icon", str(ICON), "--", html.escape(title), html.escape(body)],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=4, check=True)


def dispatch(step, name):
    step.validate()
    if step.kind == "note":
        notify(name, step.target)
        return
    if step.kind == "app":
        info = DesktopInfo.new(step.target)
        if info is None or not info.should_show() or step.target == APP_ID:
            raise ValueError("Application unavailable. Select it again in Edit.")
        accepted = info.launch([], None)
    else:
        uri = step.target
        if step.kind == "folder":
            folder = Path(step.target)
            if not folder.is_dir():
                raise ValueError("Folder unavailable. Check its location.")
            uri = folder.as_uri()
        accepted = Gio.AppInfo.launch_default_for_uri(uri, None)
    if not accepted:
        raise ValueError("The desktop could not open this destination.")


def execute(workflow, cancelled):
    """Submit one ordered snapshot. Never continue on error or replay a blocked tap."""
    if not workflow.enabled:
        return "Workflow disabled."
    workflow.validate()
    for index, step in enumerate(workflow.steps, 1):
        if cancelled.is_set():
            return "Stopped before the next action."
        if not session_active():
            return "Blocked. Could not confirm an active, unlocked session."
        if cancelled.is_set():
            return "Stopped before the next action."
        try:
            dispatch(step, workflow.name)
        except ValueError as exc:
            return f"Action {index} failed. {exc}"
        except (GLib.Error, OSError, subprocess.SubprocessError):
            return f"Action {index} failed. Check the application or destination."
    return f"Sent {len(workflow.steps)} action(s) to the desktop."


def login_entry():
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config / "autostart" / APP_ID


def _quoted(path):
    # Desktop Entry Exec quoting is distinct from shell quoting.
    value = str(path)
    if any(c in value for c in "\r\n\t"):
        raise ValueError("Unsupported installation path.")
    for char in ('\\', '"', '`', '$'):
        value = value.replace(char, '\\' + char)
    return '"' + value.replace('\\', '\\\\').replace('%', '%%') + '"'


def write_launcher(path, login=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    command = f"{_quoted(sys.executable)} {_quoted(BASE / 'app.py')}"
    if login:
        command += " --login"
    content = f"""[Desktop Entry]
Version=1.0
Type=Application
Name=NFC Workflows
Comment=Run a saved desktop workflow by tapping a card
Exec={command}
Icon={ICON}
Terminal=false
StartupNotify=false
StartupWMClass=Nfc-workflows
Categories=Utility;
"""
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        f.write(content)
    os.replace(f.name, path)


def set_login(enabled):
    if enabled:
        write_launcher(login_entry(), login=True)
    else:
        login_entry().unlink(missing_ok=True)


def install():
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    write_launcher(data / "applications" / APP_ID)
    set_login(True)


def screen_bounds(width, height):
    """Fit either display. Tk reports the whole X11 desktop, including gaps."""
    try:
        output = subprocess.check_output(
            ["/usr/bin/xrandr", "--listactivemonitors"], text=True,
            stderr=subprocess.DEVNULL, timeout=1)
    except (OSError, subprocess.SubprocessError):
        return width, height
    for w, h in re.findall(r"(\d+)/\d+x(\d+)/\d+[+-]\d+[+-]\d+", output):
        if int(w) and int(h):
            width, height = min(width, int(w)), min(height, int(h))
    return width, height
