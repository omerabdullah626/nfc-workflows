"""Install or remove the optional, system-managed NFC reader for one local user."""

import hashlib
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile

UNITS = Path("/etc/systemd/system")
SOCKET = "nfc-workflows.socket"
SERVICE = "nfc-workflows@.service"
HELPER = Path("/usr/local/lib/nfc-workflows-monitor.py")
DIGEST = "57816d0f08425a9bfca1cc654fa5cd0843cf616556a51c96d06c8c26e268e3aa"
SYSTEMCTL = "/usr/bin/systemctl"


def units(uid):
    if type(uid) is not int or uid <= 0:
        raise ValueError("A regular user's UID is required")
    return {
        SOCKET: f"""[Unit]
Description=NFC Workflows reader socket

[Socket]
ListenStream=/run/nfc-workflows.sock
SocketUser={uid}
SocketMode=0600
Accept=yes
MaxConnections=1
RemoveOnStop=yes

[Install]
WantedBy=sockets.target
""",
        SERVICE: f"""[Unit]
Description=NFC Workflows reader
PartOf={SOCKET}

[Service]
ExecStart=/usr/bin/python3 -I -S -B {HELPER} --monitor
StandardInput=socket
StandardOutput=socket
StandardError=journal
DynamicUser=yes
CapabilityBoundingSet=CAP_NET_ADMIN
AmbientCapabilities=CAP_NET_ADMIN
RestrictAddressFamilies=AF_NETLINK AF_NFC
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictNamespaces=yes
RestrictSUIDSGID=yes
LockPersonality=yes
MemoryDenyWriteExecute=yes
LimitCORE=0
"""
    }


def write_file(path, data):
    # Install complete root-owned snapshots. Never execute files from the checkout at login.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp.write(data)
        os.fchmod(temp.fileno(), 0o644)
    os.replace(temp.name, path)


def install(uid):
    source = Path(__file__).with_name("nfc_monitor.py").read_bytes()
    if hashlib.sha256(source).hexdigest() != DIGEST:
        sys.exit("Reader version mismatch. Update the setup script and monitor together.")
    files = units(uid)
    HELPER.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    write_file(HELPER, source)
    for name, content in files.items():
        write_file(UNITS / name, content.encode())
    subprocess.run([SYSTEMCTL, "daemon-reload"], check=True)
    subprocess.run([SYSTEMCTL, "enable", SOCKET], check=True)
    subprocess.run([SYSTEMCTL, "restart", SOCKET], check=True)
    subprocess.run([SYSTEMCTL, "is-active", "--quiet", SOCKET], check=True)


def remove():
    if (UNITS / SOCKET).exists():
        subprocess.run([SYSTEMCTL, "disable", "--now", SOCKET], check=True)
    for path in (UNITS / SOCKET, UNITS / SERVICE, HELPER):
        path.unlink(missing_ok=True)
    subprocess.run([SYSTEMCTL, "daemon-reload"], check=True)


if __name__ == "__main__":
    if os.geteuid() != 0 or not os.environ.get("SUDO_UID"):
        sys.exit("Run sudo /usr/bin/python3 -I -S reader_setup.py from your normal account.")
    if sys.argv[1:] == ["--remove"]:
        remove()
        print("Reader service removed. Card assignments are unchanged.")
    elif len(sys.argv) == 1:
        user = pwd.getpwuid(int(os.environ["SUDO_UID"]))
        install(user.pw_uid)
        print(f"Reader enabled for {user.pw_name}. Quit and reopen NFC Workflows.")
    else:
        sys.exit("Expected no options or --remove.")
