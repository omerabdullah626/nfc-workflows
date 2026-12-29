"""Wire-level tests. Every socket is replaced before starting a monitor."""

import ctypes
import errno
import gc
import io
import os
import queue
import socket
import select
import struct
import subprocess
import threading
import unittest
import weakref
from pathlib import Path
from unittest.mock import Mock, patch

import nfc_launcher
import nfc_monitor
from nfc_monitor import NfcTagMonitor


def attr(kind, data):
    return struct.pack("=HH", len(data) + 4, kind) + data + bytes(-len(data) % 4)


def number(kind, value):
    return attr(kind, struct.pack("=I", value))


def packet(family, seq, data, flags=0):
    return struct.pack("=IHHII", 16 + len(data), family, flags, seq, 0) + data


def message(cmd, attrs, seq=0, family=42, flags=0):
    return packet(family, seq, bytes([cmd, 1, 0, 0]) + attrs, flags)


INDEX = number(1, 2)
MASK = number(3, 0x126)
DEVICE = INDEX + attr(2, b"nfc2\0") + MASK
GROUPS = attr(1, attr(1, b"other\0") + number(2, 10))
GROUPS += attr(0x8002, attr(1, b"events\0") + number(2, 77))
FAMILY = attr(1, struct.pack("=H", 42)) + attr(2, b"nfc\0")


TARGET = number(4, 99) + number(3, 0x34) + attr(7, b"secret")
DETAIL = {"device_name": "nfc2", "device_index": 2}


def lost(name=b"nfc2", target=99):
    return message(12, attr(2, name + b"\0") + number(4, target))


def found():
    return message(9, INDEX)


def done(seq, status=0, flags=2):
    return packet(3, seq, struct.pack("=i", status), flags)


class Datagram(bytearray):
    pass


class FakeTarget:
    def __init__(self):
        self.closed = False

    def fileno(self):
        return 123

    def close(self):
        self.closed = True


class FakeSocket:
    def __init__(self):
        self.inbox = queue.Queue()
        self.closed = threading.Event()
        self.started = threading.Event()
        self.second_started = threading.Event()
        self.third_started = threading.Event()
        self.start_count = 0
        self.start_events = []
        self.requests = []
        self.family = FAMILY + attr(0x8007, GROUPS)
        self.device = DEVICE
        self.device_is_up = False
        self.start_error = 0
        self.dev_up_error = 0
        self.dump = lambda seq: [message(8, TARGET, seq, flags=2), done(seq)]
        self.dump_refs = []
        self.dump_sent = threading.Event()
        self.waiting_for_done = threading.Event()
        self.before_ack = b""
        self.separate_before_ack = []
        self.membership = None

    def bind(self, address):
        self.address = address

    def settimeout(self, seconds):
        self.timeout = seconds

    def setsockopt(self, *args):
        self.membership = args

    def sendto(self, data, address):
        size, family, flags, seq, pid, cmd = struct.unpack_from("=IHHIIB", data)
        self.requests.append((family, cmd, flags, data[20:], address))
        if family == 16:
            reply = message(1, self.family, seq, 16)
        elif cmd == 1:
            reply = message(1, self.device, seq)
        elif cmd == 8:
            for part in self.dump(seq):
                data = Datagram(part)
                self.dump_refs.append(weakref.ref(data))
                self.inbox.put((data, (0, 0)))
            self.dump_sent.set()
            return size
        elif cmd in (2, 3, 7):
            error = self.dev_up_error if cmd == 2 else 0
            if cmd == 2 and not error:
                self.device_is_up = True
            elif cmd == 2 and error == errno.EALREADY:
                self.device_is_up = True
            elif cmd == 3 and not error:
                self.device_is_up = False
            reply = packet(2, seq, struct.pack("=i", -error) + data[:16])
        else:
            error = self.start_error if cmd == 6 else errno.EINVAL
            reply = packet(2, seq, struct.pack("=i", -error) + data[:16])
            if cmd == 6:
                for event in self.separate_before_ack:
                    self.inbox.put((event, (0, 0)))
                self.separate_before_ack.clear()
                if self.start_events:
                    self.before_ack = self.start_events.pop(0) + self.before_ack
                reply = self.before_ack + reply
                self.before_ack = b""
                self.started.set()
                self.start_count += 1
                if self.start_count == 2:
                    self.second_started.set()
                if self.start_count == 3:
                    self.third_started.set()
        self.inbox.put((reply, (0, 0)))
        return size

    def recvfrom(self, size):
        try:
            return self.inbox.get(timeout=min(self.timeout, 0.02))
        except queue.Empty:
            if self.dump_sent.is_set():
                self.waiting_for_done.set()
            raise socket.timeout

    def close(self):
        self.closed.set()


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.sock = FakeSocket()
        self.targets = []
        self.factory = self.enterContext(patch("socket.socket", side_effect=self.open_socket))
        libc = self.enterContext(patch("ctypes.CDLL")).return_value
        self.connect = libc.connect
        self.connect.return_value = 0
        self.errors = []
        self.events = queue.Queue()
        self.monitor = NfcTagMonitor(lambda *args: self.events.put(args),
                                     self.errors.append, "nfc2")
        self.addCleanup(self.monitor.stop)

    def open_socket(self, family, kind, protocol):
        if family == socket.AF_NETLINK:
            return self.sock
        self.assertEqual((family, kind, protocol), (39, socket.SOCK_SEQPACKET, 0))
        self.targets.append(FakeTarget())
        return self.targets[-1]

    def failed(self):
        self.monitor.start()
        self.assertTrue(self.sock.closed.wait(1))
        self.monitor.stop()
        self.assertFalse(self.monitor.running)
        self.assertEqual(len(self.errors), 1)
        self.assertIsInstance(self.errors[0], str)
        self.assertNotIn("secret", self.errors[0])

    def test_device_is_powered_before_poll_and_released_after_stop(self):
        self.monitor.start()
        self.assertTrue(self.sock.started.wait(1))
        self.monitor.stop()
        self.assertEqual([request[1] for request in self.sock.requests], [3, 1, 2, 6, 7, 3])
        self.assertEqual(self.sock.requests[2][3], INDEX)
        self.assertEqual(self.sock.requests[-1][3], INDEX)
        self.assertFalse(self.sock.device_is_up)

    def test_already_powered_device_is_not_taken_down(self):
        self.sock.dev_up_error = errno.EALREADY
        self.monitor.start()
        self.assertTrue(self.sock.started.wait(1))
        self.monitor.stop()
        self.assertEqual([request[1] for request in self.sock.requests], [3, 1, 2, 6, 7])
        self.assertTrue(self.sock.device_is_up)

    def test_one_private_sample_for_held_target(self):
        reader = self.monitor.reader = nfc_monitor._Reader()
        self.sock.start_events = [found(), found()]
        fields = attr(7, b"\x04abcdef")
        target = number(4, 99) + number(3, 4) + fields
        self.sock.dump = lambda seq: [message(8, target, seq, flags=2), done(seq)]
        self.monitor.start()
        self.assertEqual(self.events.get(timeout=1), ("ready", {}))
        label = nfc_monitor.card_label({7: b"\x04abcdef"}, reader.key)
        self.assertEqual(self.events.get(timeout=1), ("sample", label))
        self.assertTrue(self.sock.third_started.wait(1))
        self.assertTrue(self.events.empty())

    def test_different_card_without_loss_gets_its_own_event(self):
        reader = self.monitor.reader = nfc_monitor._Reader(key=bytes(32))
        self.sock.start_events = [found(), found()]
        values = iter([b"\x04abc", b"\x04xyz"])
        def dump(seq):
            target = number(4, 99) + number(3, 4) + attr(7, next(values))
            return [message(8, target, seq, flags=2), done(seq)]
        self.sock.dump = dump
        self.monitor.start()
        self.assertEqual(self.events.get(timeout=1), ("ready", {}))
        for uid in (b"\x04abc", b"\x04xyz"):
            label = nfc_monitor.card_label({7: uid}, reader.key)
            self.assertEqual(self.events.get(timeout=1), ("sample", label))

    def test_hce_samples_once_even_when_uid_changes_while_held(self):
        self.monitor.reader = nfc_monitor._Reader(key=bytes(32))
        self.sock.device = INDEX + attr(2, b"nfc2\0") + number(3, 0x30)
        self.sock.start_events = [found(), found()]
        ids = iter([b"\x08abc", b"\x08xyz"])

        def dump(seq):
            target = number(4, 99) + number(3, 0x30) + attr(7, next(ids))
            return [message(8, target, seq, flags=2), done(seq)]

        self.sock.dump = dump
        with patch("nfc_monitor.read_phone", return_value="a"*32) as read:
            self.monitor.start()
            self.assertEqual(self.events.get(timeout=1), ("ready", {}))
            self.assertEqual(self.events.get(timeout=1), ("sample", "a"*32))
            self.assertTrue(self.sock.third_started.wait(2))
            self.assertTrue(self.events.empty())
            read.assert_called_once()

    def test_multiple_targets_are_not_selected_for_actions(self):
        self.monitor.reader = nfc_monitor._Reader()
        self.sock.start_events = [found()]
        self.sock.dump = lambda seq: [message(8, TARGET, seq, flags=2),
                                      message(8, TARGET, seq, flags=2), done(seq)]
        self.monitor.start()
        self.assertEqual(self.events.get(timeout=1), ("ready", {}))
        self.assertEqual(self.events.get(timeout=1), ("sample", "ambiguous"))

    def test_matching_removal_rearms_immediately(self):
        self.sock.start_events = [found()]
        self.monitor.start()
        self.assertEqual(self.events.get(timeout=1), ("found", DETAIL))
        self.assertTrue(self.sock.second_started.wait(1))
        for removal in (lost(), message(12, INDEX + number(4, 99))):
            self.sock.inbox.put((removal, (0, 0)))
            self.assertEqual(self.events.get(timeout=1), ("lost", DETAIL))
            self.sock.inbox.put((found(), (0, 0)))
            self.assertEqual(self.events.get(timeout=1), ("found", DETAIL))

    def test_rearmed_poll_detects_next_tap_after_quiet(self):
        self.sock.start_events = [found()]
        with patch.object(nfc_monitor, "PRESENCE_QUIET_SECONDS", 0.05):
            self.monitor.start()
            self.assertEqual(self.events.get(timeout=1), ("found", DETAIL))
            self.assertTrue(self.sock.second_started.wait(1))
            self.assertEqual(self.events.get(timeout=1), ("lost", DETAIL))
            self.sock.inbox.put((found(), (0, 0)))
            self.assertEqual(self.events.get(timeout=1), ("found", DETAIL))
            self.assertTrue(self.sock.third_started.wait(1))
            self.monitor.stop()

    def test_explicit_lifecycle_and_exact_wire_requests(self):
        self.assertFalse(self.monitor.running)
        self.monitor.stop()
        self.factory.assert_not_called()
        self.monitor.start()
        self.assertTrue(self.sock.started.wait(1))
        self.monitor.start()
        self.assertTrue(self.monitor.running)
        self.monitor.stop()
        self.monitor.stop()
        self.factory.assert_called_once_with(socket.AF_NETLINK, socket.SOCK_RAW, 16)
        self.assertEqual(self.sock.membership, (270, 1, 77))
        self.assertEqual(self.sock.requests, [
            (16, 3, 1, attr(2, b"nfc\0"), (0, 0)),
            (42, 1, 1, INDEX, (0, 0)),
            (42, 2, 5, INDEX, (0, 0)),
            (42, 6, 5, INDEX + MASK, (0, 0)),
            (42, 7, 5, INDEX, (0, 0)),
            (42, 3, 5, INDEX, (0, 0)),
        ])
        self.assertTrue(self.sock.closed.is_set())
        self.assertFalse(self.monitor.running)
        self.assertEqual(self.errors, [])

    def test_rearms_on_repeated_detects_without_target_lost(self):
        self.sock.separate_before_ack = [message(9, number(1, 0)), found()]
        self.sock.start_events = [found()]
        self.monitor.start()
        self.assertEqual(self.events.get(timeout=1), ("found", DETAIL))
        self.assertTrue(self.sock.third_started.wait(1))
        self.assertEqual(self.sock.requests[-1], (42, 6, 5, INDEX + MASK, (0, 0)))
        self.assertEqual(self.connect.call_count, 2)
        self.assertTrue(all(target.closed for target in self.targets))
        self.assertTrue(self.events.empty())
        self.monitor.stop()
        self.assertTrue(self.sock.closed.is_set())
        self.assertEqual([r[1] for r in self.sock.requests], [3, 1, 2, 6, 8, 6, 8, 6, 7, 3])
        self.assertEqual(self.errors, [])

    def test_filters_notifications_and_stops_while_active(self):
        self.sock.before_ack = (message(9, number(1, 0)) + lost()
                                + message(9, INDEX, family=43) + message(10, INDEX)
                                + message(9, INDEX + attr(7, b"secret")))
        self.monitor.start()
        self.assertEqual(self.events.get(timeout=1), ("found", DETAIL))
        self.assertTrue(self.sock.second_started.wait(1))
        self.assertTrue(self.targets[0].closed)
        self.sock.inbox.put((lost(), (123, 0)))
        self.sock.inbox.put((lost(b"nfc20") + lost(target=98) +
                             message(12, INDEX + number(4, 98)), (0, 0)))
        self.assertFalse(self.sock.third_started.wait(0.1))
        self.monitor.stop()
        self.assertTrue(self.sock.closed.is_set())
        self.assertTrue(all(target.closed for target in self.targets))
        self.assertTrue(self.events.empty())
        self.assertEqual(self.errors, [])

    def test_dump_waits_for_matching_done_and_preserves_loss(self):
        self.sock.before_ack = message(9, INDEX)
        self.sock.dump = lambda seq: [
            message(8, number(4, 1) + number(3, 8), seq, flags=2),
            message(8, TARGET, seq, flags=2) + done(seq + 1)]
        self.monitor.start()
        self.assertTrue(self.sock.dump_sent.wait(1))
        self.assertTrue(self.sock.waiting_for_done.wait(1))
        self.assertTrue(self.events.empty())
        self.connect.assert_not_called()
        self.sock.inbox.put((lost() + packet(3, 5, b"", 2), (0, 0)))
        self.assertEqual(self.events.get(timeout=1), ("found", DETAIL))
        self.assertTrue(self.sock.second_started.wait(1))
        self.assertEqual(self.events.get(timeout=1), ("lost", DETAIL))
        self.assertTrue(self.events.empty())
        self.monitor.stop()
        self.assertEqual(self.errors, [])

    def test_stop_during_incomplete_dump(self):
        self.sock.before_ack = message(9, INDEX)
        self.sock.dump = lambda seq: [message(8, TARGET, seq, flags=2)]
        self.monitor.start()
        self.assertTrue(self.sock.waiting_for_done.wait(1))
        gc.collect()
        released = self.sock.dump_refs[0]() is None
        self.monitor.stop()
        self.assertTrue(self.sock.closed.is_set())
        self.assertEqual(self.errors, [])
        self.assertTrue(released, "Target datagram retained while waiting for DONE")
        self.connect.assert_not_called()
        self.assertTrue(self.events.empty())

    def assert_dump_failure(self, dump):
        self.sock.before_ack = message(9, INDEX)
        self.sock.dump = dump
        self.failed()
        self.assertEqual(self.targets, [])
        self.assertTrue(self.events.empty())

    def test_empty_dump_rearms_poll(self):
        self.sock.before_ack = message(9, INDEX)
        calls = [0]

        def dump(seq):
            calls[0] += 1
            if calls[0] == 1:
                return [done(seq)]
            return [message(8, TARGET, seq, flags=2), done(seq)]

        self.sock.dump = dump
        self.monitor.start()
        self.assertTrue(self.sock.second_started.wait(1))
        self.assertEqual(calls[0], 1)
        self.assertEqual([request[1] for request in self.sock.requests].count(6), 2)
        self.assertTrue(self.events.empty())
        self.monitor.stop()
        self.assertEqual(self.errors, [])
        self.assertTrue(self.sock.closed.is_set())

    def test_malformed_later_target(self):
        self.assert_dump_failure(lambda seq: [message(8, TARGET, seq, flags=2),
                                              message(8, number(4, 3), seq, flags=2) + done(seq)])

    def test_no_common_protocol(self):
        self.assert_dump_failure(lambda seq: [message(8, number(4, 0) + number(3, 8),
                                                      seq, flags=2) + done(seq)])

    def test_truncated_done(self):
        self.assert_dump_failure(lambda seq: [message(8, TARGET, seq, flags=2)
                                              + packet(3, seq, b"x", 2)])

    def test_failed_done(self):
        self.assert_dump_failure(lambda seq: [message(8, TARGET, seq, flags=2)
                                              + done(seq, -errno.EIO)])

    def test_interrupted_dump(self):
        self.assert_dump_failure(lambda seq: [message(8, TARGET, seq, flags=2)
                                              + done(seq, flags=0x12)])

    def test_unsupported_nfc_socket(self):
        self.sock.before_ack = message(9, INDEX)
        self.factory.side_effect = [self.sock, OSError(errno.EAFNOSUPPORT, "unsupported")]
        self.failed()
        self.assertIn("unsupported", self.errors[0])
        self.assertTrue(self.events.empty())

    def test_target_removed_before_connect_does_not_stop_monitor(self):
        self.sock.before_ack = found()
        self.connect.return_value = -1
        self.enterContext(patch.object(ctypes, "get_errno", return_value=errno.ENODEV))
        self.monitor.start()
        self.assertTrue(self.sock.second_started.wait(1))
        self.assertTrue(self.targets[0].closed)
        self.assertTrue(self.events.empty())
        self.assertTrue(self.errors == [])
        self.monitor.stop()

    def test_wrong_name(self):
        self.sock.device = INDEX + attr(2, b"nfc20\0") + MASK
        self.failed()
        self.assertFalse(self.sock.started.is_set())

    def test_wrong_index(self):
        self.sock.device = number(1, 3) + DEVICE[len(INDEX):]
        self.failed()
        self.assertFalse(self.sock.started.is_set())

    def test_no_protocols(self):
        self.sock.device = DEVICE[:-len(MASK)] + number(3, 0)
        self.failed()
        self.assertFalse(self.sock.started.is_set())

    def test_missing_events_group(self):
        self.sock.family = FAMILY + attr(7, attr(1, attr(1, b"other\0") + number(2, 5)))
        self.failed()
        self.assertEqual(len(self.sock.requests), 1)

    def test_truncated_attribute(self):
        self.sock.device = DEVICE[:-1]
        self.failed()
        self.assertFalse(self.sock.started.is_set())

    def test_busy_poll_is_never_stopped(self):
        self.sock.start_error = errno.EBUSY
        self.failed()
        self.assertNotIn(7, [request[1] for request in self.sock.requests])
        self.assertEqual(self.sock.requests[-1][1], 3)

    def test_malformed_notification_cleans_up(self):
        self.monitor.start()
        self.assertTrue(self.sock.started.wait(1))
        self.sock.inbox.put((message(9, attr(1, b"x") + attr(7, b"secret")), (0, 0)))
        self.assertTrue(self.sock.closed.wait(1))
        self.monitor.stop()
        self.assertEqual([request[1] for request in self.sock.requests][-2:], [7, 3])
        self.assertTrue(self.events.empty())
        self.assertEqual(len(self.errors), 1)
        self.assertNotIn("secret", self.errors[0])

    def test_unsupported_socket(self):
        self.factory.side_effect = OSError(errno.EAFNOSUPPORT, "unsupported")
        reported = queue.Queue()
        monitor = NfcTagMonitor(self.events.put, reported.put)
        self.addCleanup(monitor.stop)
        monitor.start()
        self.assertIn("unsupported", reported.get(timeout=1))


class ControlTests(unittest.TestCase):
    def test_held_tag_pause_is_interruptible(self):
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        self.addCleanup(os.close, write_fd)
        reader = nfc_monitor._Reader(read_fd)
        with patch("select.select", return_value=([], [], [])) as wait:
            reader.pause_before_repoll()
            wait.assert_called_once_with([read_fd], [], [], nfc_monitor.HELD_TAG_INTERVAL)
        os.write(write_fd, b"R")
        with self.assertRaises(nfc_monitor._Stopped):
            reader.pause_before_repoll()

    def test_removal_wait_has_a_deadline(self):
        reader = nfc_monitor._Reader(0)
        link = nfc_monitor._Netlink(Mock(), threading.Event())
        with patch("time.monotonic", return_value=10), patch(
                "select.select", return_value=([], [], [])) as wait:
            self.assertIsNone(link.wait_event(0, b"nfc0", 7, reader, 12))
            wait.assert_called_once_with([link.sock, 0], [], [], 2)

    def test_idle_wait_wakes_on_controls_and_eof(self):
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        reader = nfc_monitor._Reader(read_fd)
        sock, peer = socket.socketpair()
        with sock, peer:
            link = nfc_monitor._Netlink(sock, threading.Event())
            os.close(write_fd)
            with self.assertRaises(nfc_monitor._Stopped):
                link.wait_event(0, b"nfc0", None, reader, None)


class HelperTests(unittest.TestCase):
    def input_key(self, data=bytes(32)):
        stream = self.enterContext(patch("sys.stdin"))
        stream.buffer = io.BytesIO(data)
        stream.fileno.return_value = 0
        return stream

    @patch("nfc_monitor.NfcTagMonitor")
    def test_short_key_never_starts(self, monitor):
        self.input_key(b"partial")
        nfc_monitor.run_helper()
        monitor.assert_not_called()


    @patch("nfc_monitor.NfcTagMonitor")
    def test_helper_only_emits_presence_and_sanitized_error(self, monitor):
        def start():
            event, error = monitor.call_args.args
            event("found", {"uid": "secret"})
            event("lost", {"data": "secret"})
            error("secret")

        self.input_key()
        monitor.return_value.run.side_effect = start
        with patch("select.select", return_value=([], [], [])), patch("sys.stdout", io.StringIO()) as out:
            nfc_monitor.run_helper()
        self.assertEqual(out.getvalue().splitlines(),
                         ['{"event": "found"}', '{"event": "lost"}', '{"event": "error"}'])
        monitor.return_value.run.assert_called_once()

    @patch("nfc_monitor.NfcTagMonitor")
    def test_control_pipe_closed_before_or_after_auth(self, monitor):
        self.input_key()
        eof = ([object()], [], [])
        with patch("select.select", return_value=eof):
            nfc_monitor.run_helper()
        monitor.return_value.run.assert_not_called()
        self.input_key(b"k"*32)
        with patch("select.select", return_value=([], [], [])):
            nfc_monitor.run_helper()
        monitor.return_value.run.assert_called_once()

        self.assertEqual(monitor.return_value.reader.key, b"k"*32)

    run_command = ["/usr/bin/pkexec", "--disable-internal-agent", "/usr/bin/python3",
                   "-I", "-S", "/proc/self/fd/2", "--monitor"]

    def setUp(self):
        self.enterContext(patch("nfc_launcher.service_installed", return_value=False))
        self.reviewed = Path(nfc_monitor.__file__).read_bytes()
        self.launch = self.enterContext(patch("subprocess.Popen"))
        self.proc = self.launch.return_value
        self.proc.stdin = io.BytesIO()
        self.proc.stdout = io.BytesIO()
        self.proc.wait.return_value = 127
        self.events = []
        self.errors = queue.Queue()
        self.monitor = nfc_launcher.TagMonitor(
            lambda event, info: self.events.append((event, info)), self.errors.put, key=bytes(32))
        self.addCleanup(self.monitor.stop)

    def test_stream_and_command(self):
        self.proc.stdout = io.BytesIO(b'{"event": "found"}\n{"event": "lost"}\n{"event": "error"}\n')
        self.monitor.start()
        self.assertIn("monitor", self.errors.get(timeout=1).lower())
        self.monitor.stop()
        self.assertEqual(self.events, [("found", {}), ("lost", {})])
        self.launch.assert_called_once()
        self.assertEqual(self.launch.call_args.args[0], self.run_command)
        self.assertEqual(self.launch.call_args.kwargs["stdin"], subprocess.PIPE)
        self.assertEqual(self.launch.call_args.kwargs["stdout"], subprocess.PIPE)
        self.assertTrue(self.launch.call_args.kwargs["stderr"].closed)
        self.proc.wait.assert_called_once()

    def test_single_launch_uses_immutable_reviewed_bytes(self):
        def launch(command, **kwargs):
            snapshot = kwargs["stderr"]
            with patch.object(Path, "read_bytes", return_value=b"changed during prompt"):
                self.assertEqual(snapshot.read(), self.reviewed)
            with self.assertRaises(PermissionError):
                os.write(snapshot.fileno(), b"tamper")
            with self.assertRaises(PermissionError):
                os.ftruncate(snapshot.fileno(), 0)
            return self.proc

        self.launch.side_effect = launch
        self.monitor._authorize()
        self.launch.assert_called_once()
        self.assertEqual(self.launch.call_args.args[0], self.run_command)

    def test_unreviewed_source_refused(self):
        with patch.object(Path, "read_bytes", return_value=b"changed"):
            self.assertIn("reviewed", self.monitor._authorize())
        self.launch.assert_not_called()

    def test_sealing_failure_never_launches(self):
        with patch("fcntl.fcntl", side_effect=OSError):
            self.monitor._run()
        self.launch.assert_not_called()
        self.assertIn("verify", self.errors.get_nowait())

    def test_stop_before_launch(self):
        self.monitor.stop()
        self.monitor._authorize()
        self.launch.assert_not_called()

    def test_missing_pkexec(self):
        self.launch.side_effect = FileNotFoundError("secret")
        self.monitor.start()
        message = self.errors.get(timeout=1)
        self.assertIn("pkexec", message)
        self.assertNotIn("secret", message)

    def test_cancelled_auth(self):
        self.proc.wait.return_value = 126
        self.monitor.start()
        self.assertIn("cancel", self.errors.get(timeout=1).lower())

    def test_invalid_output_is_private(self):
        self.proc.stdout = io.BytesIO(b'{"event":"found","uid":"secret"}\n')
        self.monitor.start()
        self.assertNotIn("secret", self.errors.get(timeout=1))
        self.assertEqual(self.events, [])

    def test_stop_closes_pipe_and_reaps_without_error(self):
        reader, writer = os.pipe()
        self.proc.stdout = os.fdopen(reader, "rb")
        self.proc.stdin = os.fdopen(writer, "wb")
        launched = threading.Event()
        def launch(*args, **kwargs):
            launched.set()
            return self.proc
        self.launch.side_effect = launch
        self.monitor.start()
        self.assertTrue(launched.wait(1))
        self.monitor.stop()
        self.assertTrue(self.proc.stdin.closed)
        self.assertTrue(self.proc.stdout.closed)
        self.proc.wait.assert_called_once()
        self.assertTrue(self.errors.empty())


@unittest.skipUnless(hasattr(os, "memfd_create"), "Linux memfd required")
class SnapshotTests(unittest.TestCase):
    def test_isolated_interpreter_uses_snapshot_and_exits_on_closed_control_pipe(self):
        # Exercise the actual command without pkexec or hardware. EOF exits
        # run_helper before it opens an NFC socket.
        with nfc_launcher._sealed_helper(Path(nfc_monitor.__file__).read_bytes()) as script:
            result = subprocess.run(HelperTests.run_command[2:], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=script, timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
