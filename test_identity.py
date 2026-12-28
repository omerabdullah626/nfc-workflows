import io
import unittest
from unittest.mock import Mock, patch
import tkinter as tk

from app import Experiment, Window, summary, overlap
from nfc_monitor import session_label
from nfc_launcher import PkexecTagMonitor


class TestIdentity(unittest.TestCase):
    def test_session_bound(self):
        fields = {7: b"\x04abcdef"}
        key = bytes(32)
        label = session_label(fields, key)
        self.assertEqual(label, session_label(fields, key))
        self.assertNotIn("abcdef", label)
        self.assertNotEqual(label, session_label(fields, b"x"*32))
        self.assertNotEqual(label, session_label({7: b"\x04abcdeg"}, key))

    def test_unsupported(self):
        for fields, result in [
            ({}, "missing"), ({7: bytes(4)}, "missing"), ({7: b"\x08xyz"}, "random"),
            ({7: b"\x1fxyz"}, "nonunique"), ({7: b"abcd", 27: bytes(8)}, "ambiguous")
        ]:
            self.assertEqual(session_label(fields, bytes(32)), result)

    def test_hold_and_variation(self):
        test = Experiment()
        for _ in range(5):
            test.observe("a")
        self.assertEqual(test.samples[0], ["a"])
        test.present = False
        test.observe("b")
        self.assertIn("Changing", summary(test.samples[0]))
        self.assertIn("Consistent", summary(["a"]*5))
        self.assertFalse(overlap([["missing"], ["missing"]]))
        self.assertTrue(overlap([["a"], ["a"]]))

    def test_parser_rejects_raw_uid(self):
        for value in ("a"*32, "random", "04abcd12"):
            callback = Mock()
            monitor = PkexecTagMonitor(callback, Mock())
            monitor._process = Mock(stdout=io.BytesIO(f"sample {value}\n".encode()))
            monitor._read()
            if value == "04abcd12":
                callback.assert_not_called()
            else:
                callback.assert_called_once_with("sample", value)

    @patch("app.PkexecTagMonitor")
    def test_gui(self, monitor):
        try:
            window = Window()
        except tk.TclError as exc:
            if "display" in str(exc):
                self.skipTest(str(exc))
            raise
        self.addCleanup(window.close)
        window.post("ready", {})
        for item in ("a", "b"):
            for _ in range(5):
                window.post("sample", item)
                window.update()
                self.assertTrue(window.next.instate(["disabled"]))
                window.post("lost", {})
                window.update()
            window.next.invoke()
        self.assertEqual(window.test.samples, [["a"]*5, ["b"]*5])
        monitor.return_value.stop.assert_called_once()
