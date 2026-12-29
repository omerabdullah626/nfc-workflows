"""Drive real Tk widgets with fake NFC inputs and isolated temporary settings."""

from pathlib import Path
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import patch

import app
from nfc_monitor import card_label
from workflows import Workflow, Store, Step


class WindowTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.monitor = self.enterContext(patch("app.TagMonitor"))
        self.enterContext(patch("app.radio_issue", return_value=""))
        self.enterContext(patch("desktop.installed_apps", return_value={"test.desktop": "Test"}))
        self.actions = self.enterContext(patch("desktop.dispatch"))
        self.active = self.enterContext(patch("desktop.session_active", return_value=True))
        self.errors = []
        self.window = None
        self.addCleanup(self.cleanup)
        self.open_window()

    def open_window(self, login=False):
        store = Store(self.path)
        try:
            self.window = app.Window(store, login=login)
        except tk.TclError as exc:
            store.close()
            if "display" in str(exc):
                self.skipTest(str(exc))
            raise
        self.window.report_callback_exception = lambda *error: self.errors.append(error)
        self.window.update()

    def cleanup(self):
        if self.window:
            self.window.close()
        self.assertFalse(self.errors, self.errors)

    def emit(self, kind, value=None):
        callback = self.monitor.call_args.args[0]
        callback(kind, value)
        self.window.update()

    def arm(self):
        self.emit("ready")
        self.window.gate.ready_at = 0
        self.window.arm(self.window.generation)

    def wait_done(self):
        until = time.monotonic()+2
        while self.window.busy and time.monotonic()<until:
            self.window.update()
            time.sleep(.005)
        self.assertFalse(self.window.busy)

    def pair(self, card, name):
        window = self.window
        window.add.invoke()
        editor = window.editor
        if not window.ready:
            self.arm()
        self.emit("sample", card)
        self.assertIsNone(editor.card)
        self.emit("lost")
        window.gate.released[card] -= 1
        window.confirm_release()
        self.emit("sample", card)
        self.assertEqual(editor.card, card)
        editor.name.set(name)
        with patch("editor.simpledialog.askstring", return_value=name):
            editor.pick("note")
        editor.save()
        self.emit("lost")

    def test_enroll_two_then_relaunch_and_dispatch(self):
        self.monitor.assert_not_called()
        raw = [b"\x04coffee", b"\x04clover"]
        for uid, name in zip(raw, ["Work", "Study"]):
            self.pair(card_label({7: uid}, self.window.store.key), name)
        self.actions.assert_not_called()
        old_key = self.monitor.call_args.kwargs["key"]
        self.window.close()
        self.open_window(login=True)
        self.assertEqual(self.window.state(), "withdrawn")
        self.assertEqual(old_key, self.monitor.call_args.kwargs["key"])
        self.arm()
        for uid, name in zip(raw, ["Work", "Study"]):
            card = card_label({7: uid}, self.window.store.key)
            self.emit("sample", card)
            self.wait_done()
            self.actions.assert_called_once_with(Step("note", name), name)
            self.actions.reset_mock()
            self.emit("sample", card)
            self.actions.assert_not_called()

    def test_edit_cancel_reorder_disable_delete(self):
        self.pair("a"*32, "Work")
        w = self.window
        w.edit_selected()
        e = w.editor
        with patch("editor.simpledialog.askstring", return_value="https://example.org"):
            e.pick("web")
        e.move(-1)
        self.assertEqual(e.steps[0].kind, "web")
        e.save()
        self.assertEqual(w.selected().steps[0].kind, "web")
        w.edit_selected()
        w.editor.begin_pair()
        self.emit("sample", "b"*32)
        w.dashboard()
        self.assertEqual(w.selected().card, "a"*32)
        w.enable.invoke()
        self.assertFalse(w.selected().enabled)
        w.manual()
        self.actions.assert_not_called()
        with patch("app.messagebox.askyesno", return_value=True):
            w.delete()
        self.assertFalse(w.store.all())
        self.assertIsNone(w.monitor)

    def test_ignore_stale_paused_unknown_and_locked(self):
        self.pair("a"*32, "Work")
        w = self.window
        w.toggle_pause()
        self.assertTrue(w.store.paused)
        w.gate.released.clear()
        self.emit("sample", "a"*32)
        w.toggle_pause()
        self.emit("sample", "a"*32)
        self.emit("sample", "b"*32)
        self.emit("sample", "random")
        w.on_card("a"*32, app.now()-10)
        self.actions.assert_not_called()
        self.active.return_value = False
        w.manual()
        self.wait_done()
        self.assertIn("Blocked", w.info.get())
        self.actions.assert_not_called()

    def test_one_runner_no_queued_replay(self):
        self.pair("a"*32, "Work")
        w = self.window
        release = threading.Event()
        self.actions.side_effect = lambda *_: release.wait(1)
        w.manual()
        w.manual()
        self.assertTrue(w.busy)
        release.set()
        self.wait_done()
        self.actions.assert_called_once()

    def test_retry_and_old_generation(self):
        w = self.window
        w.add.invoke()
        stale = self.monitor.call_args.args[0]
        self.monitor.call_args.args[1]("Cancelled")
        w.update()
        self.assertFalse(w.ready)
        w.retry.invoke()
        self.arm()
        stale("sample", "a"*32)
        w.update()
        self.assertIsNone(w.editor.pairing.first)

    def test_reopening_does_not_confirm_card_removal(self):
        w = self.window
        w.add.invoke()
        self.arm()
        self.emit("sample", "a" * 32)
        self.emit("lost")
        w.show()
        self.assertFalse(w.editor.pairing.released)

    def test_zoom_keeps_unsaved_editor_and_persists(self):
        window = self.window
        window.edit()
        window.editor.name.set("Reading")
        baseline = window.font.metrics("linespace")
        for _ in range(4):
            window.larger.invoke()
        window.update()
        self.assertGreater(window.font.metrics("linespace"), baseline)
        self.assertEqual(window.editor.name.get(), "Reading")
        self.assertEqual(window.zoom, 140)
        self.assertTrue(window.larger.instate(["disabled"]))
        window.close()
        self.window = None
        self.open_window()
        self.assertEqual(self.window.zoom, 140)
        self.window.smaller.invoke()
        self.assertEqual(self.window.zoom, 130)
        self.window.resize_text(100)
        self.assertEqual(self.window.font.metrics("linespace"), baseline)

    def test_panel_controls_hidden_window_and_protects_editor(self):
        self.pair("a"*32, "Work")
        window = self.window
        with patch("indicator.Indicator") as indicator:
            window.start_indicator()
            window.hide()
            self.assertEqual(window.state(), "withdrawn")
            window.post("panel", "pause")
            window.update()
            self.assertTrue(window.paused)
            indicator.return_value.update.assert_called_with("Paused", True, True, False)
            window.post("panel", "pause")
            window.post("panel", "show")
            window.update()
            self.assertFalse(window.paused)
            self.assertEqual(window.state(), "normal")
            window.edit_selected()
            indicator.return_value.update.assert_called_with("Editing", False, True, True)
            window.panel_action("quit")
            window.panel_action("pause")
            self.assertFalse(window.paused)
            self.assertIsNotNone(window.editor)
            window.dashboard()
            window.panel_action("quit")
            self.window = None
            indicator.return_value.close.assert_called_once()

    def test_radio_off_offers_explicit_enable(self):
        w = self.window
        with patch("app.radio_issue", side_effect=[app.RADIO_OFF, "", ""]) as check:
            w.edit()
            self.assertEqual(w.retry.cget("text"), "Turn on NFC")
            self.monitor.assert_not_called()
            w.retry.invoke()
            check.assert_any_call(enable=True)
            self.assertFalse(w.retry.winfo_manager())
            self.monitor.assert_called_once()

    def test_folder_picker_cancel_then_add(self):
        w = self.window
        w.edit()
        with patch("editor.choose_folder", side_effect=[None, str(self.path)]):
            w.editor.pick("folder")
            self.assertEqual(w.editor.steps, [])
            w.editor.pick("folder")
            self.assertEqual(w.editor.steps, [Step("folder", str(self.path))])

    def test_zoom_out_shrinks_window_and_editor_can_return_to_dashboard(self):
        w = self.window
        with patch.object(w, "geometry") as geometry:
            w.resize_text(100)
            normal = geometry.call_args.args[0]
            w.smaller.invoke()
            smaller = geometry.call_args.args[0]
        self.assertLess(int(smaller.split("x")[0]), int(normal.split("x")[0]))
        minimum = w.minsize()
        w.edit()
        self.assertGreater(w.minsize()[1], minimum[1])
        w.dashboard()
        self.assertEqual(w.minsize(), minimum)

    def test_phone_setup_checks_system_reader_before_pairing(self):
        w = self.window
        with patch("nfc_launcher.phone_reader_current", return_value=False), \
                patch("app.messagebox.showinfo") as info:
            w.phone_setup()
            self.assertIn("reader_setup.py", info.call_args.args[1])
            self.assertIsNone(w.editor)
        with patch("nfc_launcher.phone_reader_current", return_value=True), \
                patch("app.messagebox.askokcancel", return_value=True):
            w.phone_setup()
            self.assertIsNotNone(w.editor)
            self.assertFalse(w.confirming)

    def test_android_setup_rejects_card_and_recovers_from_failed_phone(self):
        with patch("nfc_launcher.phone_reader_current", return_value=True), \
                patch("app.messagebox.askokcancel", return_value=True):
            self.window.phone_setup()
        w = self.window
        editor = w.editor
        self.assertTrue(editor.android)
        self.arm()
        self.emit("sample", "a"*32)
        self.assertIsNone(editor.pairing.first)
        self.assertIn("ignored", editor.prompt.cget("text"))
        self.emit("lost")
        self.emit("sample", "phone_select")
        self.assertIn("MaxSoft", editor.prompt.cget("text"))
        self.assertNotIn("Android setup", editor.prompt.cget("text"))
        self.emit("lost")
        self.emit("phone", "b"*32)
        self.assertIsNone(editor.card)
        self.emit("lost")
        w.gate.released["b"*32] -= 1
        w.confirm_release()
        self.emit("phone", "b"*32)
        self.assertEqual(editor.card, "b"*32)
        editor.name.set("Work")
        editor.steps = [Step("note", "Confirmed")]
        editor.save()
        self.actions.assert_not_called()
        w.close()
        self.open_window(login=True)
        self.arm()
        self.emit("phone", "b"*32)
        self.wait_done()
        self.actions.assert_called_once_with(Step("note", "Confirmed"), "Work")
