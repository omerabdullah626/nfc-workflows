"""Desktop integration tests without changing the radio or opening a picker."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import app
import desktop
import folder_picker


class DesktopTests(unittest.TestCase):
    def test_stacked_monitors(self):
        layout = ("Monitors: 2\n 0: +*eDP-1 3072/310x1728/170+344+2160  eDP-1\n"
                  " 1: +HDMI-1 3840/510x2160/290+0+0  HDMI-1\n")
        with patch("desktop.subprocess.check_output", return_value=layout):
            self.assertEqual(desktop.screen_bounds(3840, 3888), (3072, 1728))

    def test_only_enable_soft_blocked_nfc(self):
        with tempfile.TemporaryDirectory() as d:
            radio = Path(d)
            for key, value in dict(name="nfc0", index="4", hard="1", soft="1").items():
                (radio / key).write_text(value)
            with patch("app.Path.glob", return_value=[radio]), patch("app.subprocess.run") as run:
                self.assertIn("hardware", app.radio_issue(enable=True))
                (radio / "hard").write_text("0")
                self.assertEqual(app.radio_issue(), app.RADIO_OFF)
                run.assert_not_called()
                run.side_effect = lambda *a, **kw: (radio / "soft").write_text("0")
                self.assertEqual(app.radio_issue(enable=True), "")
                self.assertEqual(run.call_args.args[0], ["/usr/sbin/rfkill", "unblock", "4"])

    def test_local_folder_uri_and_cancellation(self):
        with tempfile.TemporaryDirectory(prefix="NFC folder ") as d:
            uri = Path(d).as_uri()
            self.assertEqual(folder_picker.local_folder((0, {"uris": [uri]})), d)
            self.assertIsNone(folder_picker.local_folder((1, {})))
            with self.assertRaises(ValueError):
                folder_picker.local_folder((0, {"uris": ["https://example.org"]}))
