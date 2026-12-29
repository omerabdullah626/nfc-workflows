"""Unprivileged Linux monitor launcher and event stream validation."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import socket
import subprocess
import threading

from nfc_monitor import _EVENTS


_SOURCE = Path(__file__).resolve().with_name("nfc_monitor.py")
_PKEXEC = ["/usr/bin/pkexec", "--disable-internal-agent"]


_SOCKET = Path("/run/nfc-workflows.sock")
_UNIT = Path("/etc/systemd/system/nfc-workflows.socket")


def service_installed():
    return _UNIT.exists() or _SOCKET.exists()


def phone_reader_current():
    """An older system copy still works for cards but cannot read NDEF shortcuts."""
    if not service_installed():
        return True
    try:
        installed = Path("/usr/local/lib/nfc-workflows-monitor.py")
        return installed.read_bytes() == _SOURCE.read_bytes()
    except OSError:
        return False


@contextmanager
def _sealed_helper(source):
    """Freeze the verified bytes before opening the authorization dialog."""
    import fcntl

    if not hasattr(os, "memfd_create") or not hasattr(os, "MFD_ALLOW_SEALING"):
        raise OSError("Sealed helper source unavailable")
    with os.fdopen(os.memfd_create("nfc_monitor.py", os.MFD_ALLOW_SEALING), "w+b") as snapshot:
        snapshot.write(source)
        snapshot.seek(0)
        # linux/fcntl.h values for Python builds missing the seal constants.
        add_seals = getattr(fcntl, "F_ADD_SEALS", 1024 + 9)
        # F_SEAL_WRITE | F_SEAL_GROW | F_SEAL_SHRINK | F_SEAL_SEAL
        fcntl.fcntl(snapshot, add_seals, 0x0f)
        if snapshot.read() != source:
            raise OSError("NFC helper snapshot verification failed")
        snapshot.seek(0)
        yield snapshot


class TagMonitor:
    """Prefer the installed reader, using polkit only on systems without it."""

    def __init__(self, on_event, on_error, *, key, device_name="nfc0"):
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError("Invalid card comparison key")
        self._key = key
        if device_name != "nfc0":
            raise ValueError("The polling helper only supports nfc0.")
        self._emit = on_event
        self._error = on_error
        self._stopped = threading.Event()
        self._thread = None
        self._process = None
        self._connection = None
        self._lock = threading.Lock()

    def start(self):
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="NFC helper", daemon=True)
        self._thread.start()

    def stop(self):
        with self._lock:
            self._stopped.set()
            if self._connection is not None:
                try:
                    self._connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            if self._process is not None:
                try:
                    self._process.stdin.close()
                except BrokenPipeError:
                    pass
        if self._thread is not None and self._thread is not threading.current_thread():
            # Polkit may still be awaiting a decision. Leave the worker to reap it.
            self._thread.join(timeout=0.5)

    def _run(self):
        try:
            if service_installed():
                message = self._connect()
            else:
                message = self._authorize()
        except (OSError, UnicodeError, ImportError):
            message = "Cannot verify or launch NFC helper. Check file permissions and pkexec."
        if message and not self._stopped.is_set():
            self._error(message)

    def _connect(self):
        # The system manager owns the listening socket in /run. Never fall back
        # to an unexpected authorization dialog if a configured service fails.
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                with self._lock:
                    if self._stopped.is_set():
                        return
                    self._connection = client
                client.settimeout(3)
                client.connect(str(_SOCKET))
                client.sendall(self._key)
                client.settimeout(None)
                with client.makefile("rb") as stream:
                    return self._events(stream) or "Reader service stopped. Click Retry."
        except PermissionError:
            return "Reader service is assigned to another account. Check reader setup."
        except OSError:
            return "Reader service unavailable. Check nfc-workflows.socket and click Retry."
        finally:
            with self._lock:
                self._connection = None

    def _authorize(self):
        source = _SOURCE.read_bytes()
        digest = hashlib.sha256(source).hexdigest()
        if digest != _SOURCE.with_suffix(".sha256").read_text(encoding="ascii").strip():
            return "NFC helper differs from the reviewed version. Check your installation."
        # pkexec closes descriptors above 2. Keep stdin/stdout for the control
        # and event pipes. The previously discarded stderr slot holds the sealed
        # script, so diagnostics cannot modify it. No checkout path runs as root.
        command = [*_PKEXEC, "/usr/bin/python3", "-I", "-S", "/proc/self/fd/2", "--monitor"]
        with _sealed_helper(source) as snapshot, self._lock:
            if self._stopped.is_set():
                return
            self._process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=snapshot)
            try:
                self._process.stdin.write(self._key)
                self._process.stdin.flush()
            except BrokenPipeError:
                pass  # Reap the failed launch below to report its polkit status.
        self._read()

    def _events(self, stream):
        message = None
        try:
            while not self._stopped.is_set():
                line = stream.readline(128)
                if not line or self._stopped.is_set():
                    break
                event = _EVENTS.get(line)
                phone = re.fullmatch(rb"phone ([0-9a-f]{32})\n", line)
                if phone:
                    self._emit("phone", phone[1].decode("ascii"))
                    continue
                match = re.fullmatch(
                    rb"sample ([0-9a-f]{32}|missing|random|nonunique|ambiguous|"
                    rb"phone_link|phone_select|phone_file|phone_text)\n", line)
                if match:
                    self._emit("sample", match[1].decode("ascii"))
                    continue
                if event not in ("found", "lost", "ready"):
                    message = "NFC tag monitoring failed. Check the reader and click Retry."
                    break
                self._emit(event, {})
        except (OSError, ValueError, RecursionError):
            message = "Lost connection to the NFC monitor."
        return message

    def _read(self):
        process = self._process
        try:
            message = self._events(process.stdout)
        finally:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass
            process.stdout.close()
            status = process.wait()
        if not self._stopped.is_set():
            if message is None:
                message = {
                    126: "NFC monitor authorization cancelled. Click Retry.",
                    127: "NFC monitor authorization failed. Check your graphical polkit agent.",
                }.get(status, "NFC monitor stopped unexpectedly. Click Retry.")
            self._error(message)
