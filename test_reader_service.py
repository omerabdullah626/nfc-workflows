"""Exercise the systemd reader transport without installing anything or opening NFC."""

from pathlib import Path
import queue
import shutil
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import nfc_launcher
import reader_setup


class ReaderServiceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "reader.sock"
        self.enterContext(patch.object(nfc_launcher, "_SOCKET", self.path))
        self.enterContext(patch.object(nfc_launcher, "_UNIT", root / reader_setup.SOCKET))

    def monitor(self):
        self.events = queue.Queue()
        self.errors = queue.Queue()
        self.prompt = self.enterContext(patch.object(nfc_launcher.TagMonitor, "_authorize"))
        reader = nfc_launcher.TagMonitor(
            lambda kind, value: self.events.put((kind, value)), self.errors.put, key=b"k"*32)
        self.addCleanup(reader.stop)
        reader.start()
        return reader

    def test_socket_events_and_shutdown(self):
        listener = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        listener.settimeout(2)
        listener.bind(str(self.path))
        listener.listen()
        reader = self.monitor()
        client, _ = listener.accept()
        with client:
            client.settimeout(2)
            self.assertEqual(client.recv(32, socket.MSG_WAITALL), b"k"*32)
            client.sendall(b'{"event": "ready"}\nsample ' + b'a'*32 + b'\n')
            self.assertEqual(self.events.get(timeout=2), ("ready", {}))
            self.assertEqual(self.events.get(timeout=2), ("sample", "a"*32))
            client.sendall(b"sample phone_select\nphone " + b"b"*32 + b"\n")
            self.assertEqual(self.events.get(timeout=2), ("sample", "phone_select"))
            self.assertEqual(self.events.get(timeout=2), ("phone", "b"*32))
            reader.stop()
            self.assertEqual(client.recv(1), b"")
        self.assertTrue(self.errors.empty())
        self.prompt.assert_not_called()

    def test_inactive_service_does_not_prompt(self):
        nfc_launcher._UNIT.touch()
        self.monitor()
        self.assertIn("service unavailable", self.errors.get(timeout=2))
        self.prompt.assert_not_called()

    def test_install_and_remove(self):
        folder = self.path.parent
        helper = folder / "monitor.py"
        with patch.object(reader_setup, "UNITS", folder), patch.object(reader_setup, "HELPER", helper), \
                patch("reader_setup.subprocess.run") as run:
            reader_setup.install(1000)
            self.assertEqual(helper.read_bytes(), nfc_launcher._SOURCE.read_bytes())
            self.assertIn("SocketUser=1000\nSocketMode=0600", nfc_launcher._UNIT.read_text())
            self.assertIn(str(helper), (folder / reader_setup.SERVICE).read_text())
            run.assert_any_call([reader_setup.SYSTEMCTL, "enable", reader_setup.SOCKET], check=True)
            reader_setup.remove()
            self.assertEqual(list(folder.iterdir()), [])

    @unittest.skipUnless(shutil.which("systemd-analyze"), "requires systemd")
    def test_systemd_configuration(self):
        paths = []
        for name, content in reader_setup.units(1000).items():
            path = self.path.parent / name
            path.write_text(content)
            paths.append(str(path))
        subprocess.run(["systemd-analyze", "verify", *paths], check=True, timeout=15)

    def test_no_root_or_unit_injection(self):
        for invalid in (0, -1, "1000\nSocketMode=0666"):
            with self.assertRaises(ValueError):
                reader_setup.units(invalid)

    def test_helper_with_socket_stdio(self):
        # Same FDs as StandardInput=socket and StandardOutput=socket. End the
        # session before sending a full key, so the reader never opens nfc0.
        client, server = socket.socketpair()
        with client, server:
            with subprocess.Popen(["/usr/bin/python3", "-I", "-S", "-B",
                                   str(nfc_launcher._SOURCE), "--monitor"],
                                  stdin=server, stdout=server) as helper:
                client.sendall(b"short key")
                client.shutdown(socket.SHUT_WR)
                self.assertEqual(helper.wait(timeout=3), 0)
