"""Standalone Linux NFC helper. Only standard library imports work under python -I -S."""

import errno
import hashlib
import json
import os
import re
import select
import socket
import struct
import sys
import threading
import time
from collections import deque
from contextlib import closing


# linux/{netlink,genetlink,nfc}.h. Wire integers are native endian.
NETLINK_GENERIC, SOL_NETLINK, NETLINK_ADD_MEMBERSHIP = 16, 270, 1
NLMSG_ERROR, NLMSG_DONE = 2, 3
NLM_F_REQUEST, NLM_F_ACK, NLM_F_DUMP, NLM_F_DUMP_INTR = 1, 4, 0x300, 0x10
GENL_ID_CTRL, CTRL_CMD_NEWFAMILY, CTRL_CMD_GETFAMILY = 16, 1, 3
FAMILY_ID, FAMILY_NAME, MCAST_GROUPS = 1, 2, 7
GROUP_NAME, GROUP_ID = 1, 2
GET_DEVICE, DEV_UP, DEV_DOWN, START_POLL, STOP_POLL, GET_TARGET = 1, 2, 3, 6, 7, 8
TARGETS_FOUND, TARGET_LOST = 9, 12
DEVICE_INDEX, DEVICE_NAME, PROTOCOLS, TARGET_INDEX = 1, 2, 3, 4
AF_NFC = getattr(socket, "AF_NFC", 39)
NFC_SOCKPROTO_RAW = 0
NFC_PROTOCOL_MASK = 0xfe  # Linux NFC protocol numbers 1 through 7
PRESENCE_QUIET_SECONDS = 2.0
HELD_TAG_INTERVAL = 0.25
_HEADER = struct.Struct("=IHHII")
_ATTR = struct.Struct("=HH")


def _attr(kind, value):
    return _ATTR.pack(4 + len(value), kind) + value + bytes(-len(value) % 4)


def _records(data, header):
    """Walk aligned messages or attributes without decoding unused values."""
    data = memoryview(data)
    while data:
        if len(data) < header.size:
            raise ValueError("Truncated netlink header")
        length, *fields = header.unpack_from(data)
        if not header.size <= length <= len(data):
            raise ValueError("Invalid netlink record length")
        yield (*fields, data[header.size:length])
        data = data[(length + 3) & ~3:]


def _attrs(data, *wanted):
    result = {}
    for kind, value in _records(data, _ATTR):
        kind &= 0x3fff  # strip NLA flags, including NLA_F_NESTED
        if kind in wanted:
            if kind in result:
                raise ValueError("Duplicate netlink attribute")
            result[kind] = value
    return result


def _number(attrs, kind, fmt="=I"):
    value = attrs.get(kind)
    if value is None or len(value) != struct.calcsize(fmt):
        raise ValueError("Missing or invalid numeric netlink attribute")
    return struct.unpack(fmt, value)[0]


def _generic(data):
    if len(data) < 4:
        raise ValueError("Truncated generic netlink header")
    return data[0], data[4:]


def _connect_target(sock, device, target, protocol):
    import ctypes

    # Python sockets lack a sockaddr_nfc address converter. Linux lays out
    # the family followed by two padding bytes and three native u32 fields.
    address = struct.pack("=H2xIII", AF_NFC, device, target, protocol)
    address_buffer = ctypes.create_string_buffer(address)
    connect = ctypes.CDLL(None, use_errno=True).connect
    connect.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint)
    connect.restype = ctypes.c_int
    if connect(sock.fileno(), ctypes.byref(address_buffer), len(address)) < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _check_status(data):
    if len(data) < 4:
        raise ValueError("Truncated netlink status")
    status = struct.unpack_from("=i", data)[0]
    if status < 0:
        raise OSError(-status, os.strerror(-status))
    if status:
        raise ValueError("Invalid netlink status")


# Only the two explicit public ID fields in linux/nfc.h. Never use a
# discovery index or the rest of a radio response as a device identity.
NFCID1, ISO15693_UID = 7, 27


def card_label(fields, key):
    """Opaque comparison label scoped to a single user database."""
    if NFCID1 in fields and ISO15693_UID in fields:
        return "ambiguous"
    if NFCID1 in fields:
        uid = bytes(fields[NFCID1])
        if len(uid) not in (4, 7, 10):
            return "missing"
        if len(uid) == 4 and uid[0] == 0x08:
            return "random"
        if len(uid) == 4 and uid[0] & 0x0f == 0x0f:
            return "nonunique"
        namespace = b"A"
    elif ISO15693_UID in fields and len(fields[ISO15693_UID]) == 8:
        namespace, uid = b"V", bytes(fields[ISO15693_UID])
    else:
        return "missing"
    if not any(uid) or all(value == 255 for value in uid):
        return "missing"
    return hashlib.blake2b(namespace + uid, key=key, digest_size=16).hexdigest()


def phone_label(message, key):
    """Accept one short NFC Forum Text record with an explicit workflow name."""
    if (len(message) < 6 or message[:2] != b"\xd1\x01" or
            message[2] != len(message) - 4 or message[3] != ord("T")):
        return "random"
    language_len = message[4]
    if language_len > 63 or not re.fullmatch(rb"[a-zA-Z0-9-]*", message[5:5+language_len]):
        return "random"  # Reject reserved bits and UTF-16.
    text = message[5+language_len:]
    if not re.fullmatch(rb"(?:nfcwf:)?[A-Za-z0-9_-]{1,48}", text):
        return "random"
    return hashlib.blake2b(b"phone\0" + text, key=key, digest_size=16).hexdigest()


def read_phone(raw, key, stopped, trace=None):
    """Read only a public, short Type 4 NDEF message. Never try wallet applications."""
    deadline = time.monotonic() + 1.5

    def exchange(command):
        remaining = deadline - time.monotonic()
        if stopped.is_set() or remaining <= 0:
            raise TimeoutError
        raw.settimeout(min(remaining, 0.6))
        raw.sendall(command)
        packet = raw.recv(260)
        if trace:
            status = packet[-2:].hex() if len(packet) >= 3 else "short"
            trace(f"{stage}  status={status}  data length={max(0, len(packet)-3)}")
        if len(packet) < 3 or packet[0] != 0 or packet[-2:] != b"\x90\x00":
            raise ValueError
        return packet[1:-2]

    def read(offset, length):
        data = exchange(struct.pack(">BBHB", 0, 0xb0, offset, length))
        if len(data) != length:
            raise ValueError
        return data

    try:
        stage = "NDEF select"
        exchange(bytes.fromhex("00 A4 04 00 07 D2760000850101 00"))
        stage = "CC select"
        exchange(bytes.fromhex("00 A4 00 0C 02 E103"))
        stage = "CC read"
        cc = read(0, 15)
        chunk = int.from_bytes(cc[3:5], "big")
        if (cc[7:9] != b"\x04\x06" or cc[13] or chunk < 15 or
                cc[9:11] in (b"\0\0", b"\xe1\x03", b"\xff\xff")):
            return "phone_file"
        stage = "File select"
        exchange(bytes.fromhex("00 A4 00 0C 02") + cc[9:11])
        stage = "Length read"
        size = int.from_bytes(read(0, 2), "big")
        capacity = int.from_bytes(cc[11:13], "big")
        if trace:
            trace(f"NDEF length={size}, advertised capacity={capacity}, chunk={chunk}")
        if not 6 <= size <= 122 or size + 2 > capacity:
            return "phone_file"
        stage = "Message read"
        data = b"".join(read(2 + i, min(chunk, size - i)) for i in range(0, size, chunk))
        if trace:
            if data[:2] == b"\xd1\x01" and data[3] == 84:
                trace(f"Text record, language length={data[4] & 63}, UTF16={bool(data[4] & 128)}")
            else:
                trace(f"Other format. Short={bool(data[0] & 16)}, TNF={data[0]&7}, type length={data[1]}")
        label = phone_label(data, key)
        return "phone_text" if label == "random" else label
    except (OSError, ValueError) as exc:
        if trace:
            trace(f"{stage}  {type(exc).__name__}")
        if isinstance(exc, OSError):
            return "phone_link"
        return "phone_select" if stage == "NDEF select" else "phone_file"


class _Stopped(Exception):
    """A request was cancelled by the monitor's owner."""


class _Netlink:
    def __init__(self, sock, stopped):
        self.stopped = stopped
        self.sock = sock
        self.seq = 0
        self.pending = deque()
        self.events = deque()
        self.family = None

    def receive(self):
        if not self.pending:
            try:
                data, sender = self.sock.recvfrom(65536)
            except socket.timeout:
                return None
            if sender[0] != 0:
                return None
            self.pending.extend(_records(data, _HEADER))
        if not self.pending:
            return None
        family, flags, seq, pid, body = self.pending.popleft()
        if seq == 0 and family == self.family:
            cmd, attrs = _generic(body)
            if cmd == TARGETS_FOUND:
                index = _number(_attrs(attrs, DEVICE_INDEX), DEVICE_INDEX)
                self.events.append((cmd, index, None))
            elif cmd == TARGET_LOST:
                fields = _attrs(attrs, DEVICE_NAME, DEVICE_INDEX, TARGET_INDEX)
                if TARGET_INDEX in fields:
                    if DEVICE_NAME in fields:
                        source = bytes(fields[DEVICE_NAME])
                    elif DEVICE_INDEX in fields:
                        source = _number(fields, DEVICE_INDEX)
                    else:
                        return family, seq, flags, body
                    self.events.append((cmd, source, _number(fields, TARGET_INDEX)))
        return family, seq, flags, body

    def request(self, family, cmd, attrs, reply=None, *, target_protocols=None,
                allow_stopped=False, reader=None):
        self.seq += 1
        flags = NLM_F_REQUEST
        dumping = target_protocols is not None
        selected = None
        saw_target = False
        if dumping:
            flags |= NLM_F_DUMP
        elif reply is None:
            flags |= NLM_F_ACK
        body = struct.pack("=BBH", cmd, 1, 0) + attrs
        header = _HEADER.pack(16 + len(body), family, flags, self.seq, 0)
        self.sock.sendto(header + body, (0, 0))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if self.stopped.is_set() and not allow_stopped:
                raise _Stopped
            record = self.receive()
            if record is None or record[1] != self.seq:
                continue
            kind, _, flags, data = record
            if dumping and flags & NLM_F_DUMP_INTR:
                raise ValueError("Interrupted NFC target dump")
            if kind == NLMSG_ERROR:
                _check_status(data)
                if dumping:
                    continue
                if reply is None:
                    return
            elif dumping and kind == NLMSG_DONE:
                if data:
                    _check_status(data)
                if selected is None:
                    if not saw_target:
                        return None
                    raise ValueError("No compatible NFC target found")
                return selected
            elif kind == family:
                response, values = _generic(data)
                if response == reply:
                    if not dumping:
                        return values
                    fields = _attrs(values, TARGET_INDEX, PROTOCOLS, NFCID1, ISO15693_UID)
                    target = _number(fields, TARGET_INDEX)
                    common = _number(fields, PROTOCOLS) & target_protocols & NFC_PROTOCOL_MASK
                    if reader is not None:
                        reader.label = "ambiguous" if saw_target else card_label(fields, reader.key)
                    saw_target = True
                    if common and selected is None:
                        protocol = (common & -common).bit_length() - 1
                        if reader and reader.label == "random" and common & (1 << 4):
                            protocol = 4
                        selected = target, protocol
                    # Attribute views also reference the unused UID bytes.
                    # Release the datagram before blocking for another part.
                    del fields, values, data, record
                    continue
            raise ValueError("Unexpected netlink response")
        raise TimeoutError("NFC netlink request timed out")

    def discover(self):
        data = self.request(GENL_ID_CTRL, CTRL_CMD_GETFAMILY,
                            _attr(FAMILY_NAME, b"nfc\0"), CTRL_CMD_NEWFAMILY)
        attrs = _attrs(data, FAMILY_ID, FAMILY_NAME, MCAST_GROUPS)
        self.family = _number(attrs, FAMILY_ID, "=H")
        if self.family <= GENL_ID_CTRL or attrs.get(FAMILY_NAME) != b"nfc\0":
            raise ValueError("Invalid NFC netlink family")
        for _, group in _records(attrs.get(MCAST_GROUPS, b""), _ATTR):
            fields = _attrs(group, GROUP_NAME, GROUP_ID)
            if fields.get(GROUP_NAME) == b"events\0":
                group_id = _number(fields, GROUP_ID)
                if group_id:
                    return group_id
        raise ValueError("NFC events group unavailable")

    def monitor(self, name, index, emit, reader=None):
        group = self.discover()
        if self.stopped.is_set():
            return
        device = _attr(DEVICE_INDEX, struct.pack("=I", index))
        data = self.request(self.family, GET_DEVICE, device, GET_DEVICE)
        attrs = _attrs(data, DEVICE_INDEX, DEVICE_NAME, PROTOCOLS)
        wire_name = name.encode("ascii") + b"\0"
        if (_number(attrs, DEVICE_INDEX) != index or
                attrs.get(DEVICE_NAME) != wire_name):
            raise ValueError("NFC device does not match requested name and index")
        protocols = _number(attrs, PROTOCOLS)
        if not protocols:
            raise ValueError("NFC device has no supported protocols")
        poll = device + _attr(PROTOCOLS, bytes(attrs[PROTOCOLS]))
        self.sock.setsockopt(SOL_NETLINK, NETLINK_ADD_MEMBERSHIP, group)
        ready = False
        powered_here = False
        polling = False
        present = False
        target = None
        last_found = 0.0
        last_label = None
        held_phone = None
        try:
            try:
                self.request(self.family, DEV_UP, device)
                powered_here = True
            except OSError as exc:
                if exc.errno != errno.EALREADY:
                    raise
            while not self.stopped.is_set():
                # Bound repeat activations while a tag is held. Closing the
                # control pipe interrupts the pause. The first detection has no delay.
                if present and reader is not None:
                    reader.pause_before_repoll()
                try:
                    self.request(self.family, START_POLL, poll)
                except _Stopped:
                    polling = None  # Closing this netlink socket cancels an uncertain start.
                    raise
                polling = True
                if reader is not None and not ready:
                    emit("ready", {})
                    ready = True
                while not self.stopped.is_set():
                    deadline = last_found + PRESENCE_QUIET_SECONDS if present else None
                    event = self.wait_event(index, wire_name, target, reader, deadline)
                    if event != TARGETS_FOUND:
                        if present and (event == TARGET_LOST or
                                        time.monotonic() - last_found >= PRESENCE_QUIET_SECONDS):
                            emit("lost", {"device_name": name, "device_index": index})
                            present = False
                        continue
                    polling = False  # TARGETS_FOUND ends the kernel poll.
                    selection = self.request(self.family, GET_TARGET, device, GET_TARGET,
                                             target_protocols=protocols, reader=reader)
                    if selection is None:  # A tag left between TARGETS_FOUND and GET_TARGET.
                        if present:
                            emit("lost", {"device_name": name, "device_index": index})
                            present = False
                        break
                    now = time.monotonic()
                    expired = present and now - last_found >= PRESENCE_QUIET_SECONDS
                    target, protocol = selection
                    if self.stopped.is_set():
                        return
                    try:
                        with closing(socket.socket(AF_NFC, socket.SOCK_SEQPACKET,
                                                   NFC_SOCKPROTO_RAW)) as raw:
                            _connect_target(raw, index, target, protocol)
                            if reader and reader.trace and not present:
                                reader.trace(f"Protocol {protocol}, random ID={reader.label == 'random'}")
                            if reader is not None and protocol == 4 and reader.label == "random":
                                # HCE may stop responding after a successful read. Keep one
                                # presentation until removal, without repeated APDU exchanges.
                                if not present or expired or held_phone is None:
                                    value = read_phone(raw, reader.key, self.stopped, reader.trace)
                                    held_phone = value if re.fullmatch("[0-9a-f]{32}", value) else None
                                    reader.label = value
                                else:
                                    reader.label = held_phone
                            else:
                                held_phone = None
                    except OSError as exc:
                        gone_errors = {errno.ENODEV, errno.ENXIO, errno.ENOTCONN,
                                       getattr(errno, "EHOSTDOWN", -1)}
                        if exc.errno not in gone_errors:
                            raise
                        if present:
                            emit("lost", {"device_name": name, "device_index": index})
                            present = False
                        break
                    if expired:
                        emit("lost", {"device_name": name, "device_index": index})
                    changed = reader is not None and reader.label != last_label
                    if not present or expired or changed:
                        if reader is not None:
                            last_label = reader.label
                            emit("phone" if held_phone else "sample", reader.label)
                        else:
                            emit("found", {"device_name": name, "device_index": index})
                    present = True
                    last_found = time.monotonic()
                    # Releasing the raw socket deactivates this target. Restart
                    # polling; NCI drivers may not send TARGET_LOST on tag removal.
                    break
        finally:
            if polling is True:
                try:
                    self.request(self.family, STOP_POLL, device, allow_stopped=True)
                except OSError:
                    polling = None
                else:
                    polling = False
            if powered_here and polling is False:
                try:
                    self.request(self.family, DEV_DOWN, device, allow_stopped=True)
                except OSError:
                    pass

    def wait_event(self, index, wire_name, target, reader, deadline):
        """Wait indefinitely when idle. A detected tag adds one removal deadline."""
        while not self.stopped.is_set():
            if self.events:
                cmd, source, lost_target = self.events.popleft()
                if cmd == TARGETS_FOUND and source == index:
                    return cmd
                if cmd == TARGET_LOST and source in (index, wire_name) and lost_target == target:
                    return cmd
                continue
            timeout = None if deadline is None else deadline - time.monotonic()
            if timeout is not None and timeout <= 0:
                return None
            if not self.pending and reader and reader.control is not None:
                ready, _, _ = select.select([self.sock, reader.control], [], [], timeout)
                if not ready:
                    return None
                if reader.control in ready:
                    raise _Stopped
            self.receive()
        return None


class NfcTagMonitor:
    """Listen for presence and balance NFC power-up only when needed."""

    def __init__(self, on_event, on_error=None, device_name="nfc0"):
        self.reader = None
        self._emit = on_event
        self._error = on_error
        self._name = device_name
        self._lock = threading.Lock()
        self._thread = None
        self._stopped = threading.Event()

    @property
    def running(self):
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopped.clear()
            self._thread = threading.Thread(target=self.run, name="NFC monitor", daemon=True)
            self._thread.start()

    def stop(self):
        with self._lock:
            self._stopped.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()

    def run(self):
        """Run inline in the helper, or on a thread when started by start()."""
        try:
            if not hasattr(socket, "AF_NETLINK"):
                raise RuntimeError("Linux netlink is unavailable")
            if not re.fullmatch(r"nfc(0|[1-9][0-9]{0,9})", self._name):
                raise ValueError("Invalid NFC device name")
            index = int(self._name[3:])
            if index > 0xffffffff:
                raise ValueError("Invalid NFC device index")
            with closing(socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_GENERIC)) as sock:
                sock.bind((0, 0))
                sock.settimeout(0.1)
                _Netlink(sock, self._stopped).monitor(self._name, index, self._emit, self.reader)
        except _Stopped:
            return
        except Exception as exc:
            if self._error is not None:
                self._error(f"NFC monitor: {exc}")


# Presence messages never contain card fields.
_LINES = {event: json.dumps({"event": event}) + "\n"
          for event in ("found", "lost", "error", "ready")}
_EVENTS = {line.encode("ascii"): event for event, line in _LINES.items()}


class _Reader:
    """Read one fixed-width comparison key. Subsequent input or EOF means stop."""

    def __init__(self, control=None, key=None):
        self.control = control
        self.trace = None
        self.key = os.urandom(32) if key is None else key
        self.label = "missing"

    def pause_before_repoll(self):
        if self.control is None and self.trace:
            time.sleep(HELD_TAG_INTERVAL)
        if self.control is not None and select.select([self.control], [], [], HELD_TAG_INTERVAL)[0]:
            raise _Stopped


def run_helper():
    """Only monitor nfc0. EOF stops the helper. No caller-supplied card commands."""
    def send(event, _info=None):
        if event in ("sample", "phone"):
            print(event, _info, flush=True)
        else:
            print(_LINES[event], end="", flush=True)

    # No filesystem paths, action definitions or card commands cross this pipe.
    key = sys.stdin.buffer.read(32)
    if len(key) != 32 or select.select([sys.stdin], [], [], 0)[0]:
        return  # The app stopped while the authorization dialog was open.
    monitor = NfcTagMonitor(send, lambda _message: send("error"))
    monitor.reader = _Reader(sys.stdin.fileno(), key)
    monitor.run()


def check_phone():
    """Interactive two-tap diagnostic. Never output an identifier or tag contents."""
    first = None
    reader = _Reader()
    reader.trace = lambda text: print(text, flush=True)

    def event(kind, value):
        nonlocal first
        if kind == "ready":
            print("Ready. Tap and hold the emulating phone.", flush=True)
        elif kind == "lost":
            print("Ready for next tap.", flush=True)
        elif kind in ("sample", "phone"):
            if kind != "phone":
                print("Lift away. Restart Text emulation and tap again. Ctrl+C to stop.", flush=True)
                return
            if first is None:
                first = value
                print("First tap read. Lift away and restart Emulate if it stopped.", flush=True)
            else:
                print("Two taps matched." if value == first else "Two taps differed.", flush=True)
                raise _Stopped

    monitor = NfcTagMonitor(event, lambda msg: print("Reader unavailable.", msg, flush=True))
    monitor.reader = reader
    try:
        monitor.run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    if sys.argv[1:] == ["--check-phone"]:
        check_phone()
        sys.exit(0)
    if sys.argv[1:] != ["--monitor"]:
        sys.exit(2)
    run_helper()
