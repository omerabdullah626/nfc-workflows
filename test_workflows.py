"""Workflow storage, policy, desktop adapters and separate-process restart tests."""

from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch

import desktop
from workflows import Store, Workflow, Step, MAX_STEPS


A = Workflow("a"*32, "Work", (Step("web", "https://example.org"), Step("note", "Opened")))
B = Workflow("b"*32, "Study", (Step("folder", "/tmp"),))


class StorageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "app"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)

    def test_two_cards_and_pause_survive_reopen(self):
        self.store.save(A)
        self.store.save(B)
        self.store.set_paused(True)
        key = self.store.key
        self.store.close()
        reopened = Store(self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.key, key)
        self.assertEqual(reopened.all(), {A.card: A, B.card: B})
        self.assertTrue(reopened.paused)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.path / "workflows.sqlite3").stat().st_mode & 0o777, 0o600)

    def test_reassign_and_reject_conflict_atomically(self):
        self.store.save(A)
        self.store.save(B)
        with self.assertRaises(ValueError):
            self.store.save(replace(A, card=B.card), original=A.card)
        with self.assertRaises(ValueError):
            self.store.save(A)
        self.assertEqual(self.store.all(), {A.card: A, B.card: B})
        edited = replace(A, card="c"*32, steps=A.steps[::-1], enabled=False)
        self.store.save(edited, original=A.card)
        self.store.remove(B.card)
        self.assertEqual(self.store.all(), {edited.card: edited})

    def test_missing_key_never_silently_orphans_cards(self):
        self.store.save(A)
        with self.store.db:
            self.store.db.execute("DELETE FROM settings")
        with self.assertRaises(ValueError):
            Store(self.path)

    def test_validation(self):
        for step in (Step("web", "file:///tmp/test"), Step("web", "https://user:secret@server"),
                     Step("web", "https://"), Step("web", "https://test:99999"),
                     Step("web", "https://site\nabc"), Step("shell", "ls"),
                     Step("folder", "relative"), Step("app", "/tmp/bad.desktop"),
                     Step("note", "x"*181)):
            with self.subTest(kind=step.kind), self.assertRaises(ValueError):
                self.store.save(replace(A, steps=(step,)))
        for invalid in (replace(A, name=""), replace(A, steps=()), replace(A, card="random"),
                        replace(A, steps=(A.steps[0],)*(MAX_STEPS + 1))):
            with self.assertRaises(ValueError):
                self.store.save(invalid)

    def test_new_process_matches_card_without_persisting_uid(self):
        script = '''
import sys
from workflows import Store, Workflow, Step
from nfc_monitor import card_label
store = Store()
for uid, name in [(b"\\x04coffee", "Work"), (b"\\x04clover", "Study")]:
    card = card_label({7: uid}, store.key)
    if sys.argv[1] == "save":
        store.save(Workflow(card, name, (Step("note", name),)))
    else:
        assert store.all()[card].name == name
store.close()
'''
        for phase in ["save", "load"]:
            subprocess.run([sys.executable, "-B", "-c", script, phase], check=True,
                           cwd=desktop.BASE, env={**os.environ, "XDG_DATA_HOME": str(self.path)})
        db = (self.path / "nfc-workflows" / "workflows.sqlite3").read_bytes()
        self.assertNotIn(b"coffee", db)
        self.assertNotIn(b"clover", db)


class RunnerTests(unittest.TestCase):
    @patch("desktop.dispatch")
    @patch("desktop.session_active", return_value=True)
    def test_ordered(self, active, dispatch):
        desktop.execute(A, threading.Event())
        self.assertEqual(dispatch.call_args_list, [call(step, A.name) for step in A.steps])
        self.assertEqual(active.call_count, 2)

    @patch("desktop.dispatch")
    @patch("desktop.session_active", side_effect=[True, False])
    def test_lock_mid_workflow(self, active, dispatch):
        self.assertIn("Blocked", desktop.execute(A, threading.Event()))
        dispatch.assert_called_once_with(A.steps[0], A.name)

    @patch("desktop.dispatch")
    @patch("desktop.session_active", return_value=True)
    def test_cancel_and_failure(self, active, dispatch):
        cancelled = threading.Event()
        cancelled.set()
        desktop.execute(A, cancelled)
        dispatch.assert_not_called()
        cancelled.clear()
        dispatch.side_effect = OSError("test")
        self.assertIn("Action 1 failed", desktop.execute(A, cancelled))
        dispatch.assert_called_once()

    def test_folder_and_https(self):
        with patch.object(desktop.Gio.AppInfo, "launch_default_for_uri") as show:
            desktop.dispatch(A.steps[0], A.name)
            show.assert_called_once_with("https://example.org", None)
            with tempfile.TemporaryDirectory(prefix="test folder ") as folder:
                desktop.dispatch(Step("folder", folder), A.name)
                show.assert_called_with(Path(folder).as_uri(), None)
            with self.assertRaises(ValueError):
                desktop.dispatch(Step("folder", folder), A.name)

    def test_app_selection(self):
        with patch.object(desktop.DesktopInfo, "new") as get:
            desktop.dispatch(Step("app", "test.desktop"), A.name)
            get.return_value.launch.assert_called_once_with([], None)
            get.return_value.should_show.return_value = False
            with self.assertRaises(ValueError):
                desktop.dispatch(Step("app", "test.desktop"), A.name)

    def test_notification_arguments(self):
        with patch("desktop.subprocess.run") as run:
            desktop.dispatch(Step("note", "--help"), "Hello")
            self.assertEqual(run.call_args.args[0][-3:], ["--", "Hello", "--help"])

    def test_login_toggle(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, XDG_DATA_HOME=directory, XDG_CONFIG_HOME=directory):
            desktop.install()
            menu = Path(directory) / "applications/nfc-workflows.desktop"
            self.assertTrue(menu.exists())
            self.assertNotIn("--login", menu.read_text())
            self.assertIn("--login", desktop.login_entry().read_text())
            desktop.set_login(False)
            self.assertFalse(desktop.login_entry().exists())
            self.assertTrue(menu.exists())
