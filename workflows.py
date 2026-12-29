"""Local workflow definitions, persistent assignments and tap admission rules."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit

KINDS = {"app": "Application", "folder": "Folder", "web": "Website", "note": "Notification"}
UNSUPPORTED = {
    "missing": "No supported public ID. Try a different card.",
    "ambiguous": "Multiple targets detected. Present just one card.",
    "random": "No Type 4 connection. Lift away and tap again with the phone unlocked.",
    "phone_link": "Connection lost. Keep the phone still over the reader until the tap registers.",
    "phone_select": "Phone detected. Start Emulate in MaxSoft and hold the unlocked phone still.",
    "phone_file": "Could not read a public NDEF file. Restart emulation in Text mode.",
    "phone_text": "Use a single Text record such as nfcwf:work, without spaces or quotes.",
    "nonunique": "This card uses a non-unique identifier. Try another card.",
}
MAX_STEPS = 20


def is_card(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def clean(value, limit):
    return (isinstance(value, str) and 0 < len(value) <= limit
            and value == value.strip() and value.isprintable())


@dataclass(frozen=True)
class Step:
    kind: str
    target: str

    def validate(self):
        value = self.target
        if self.kind not in KINDS or not clean(value, 2048):
            raise ValueError("Choose a valid action and a nonempty destination.")
        if self.kind == "web":
            try:
                url = urlsplit(value)
                valid = (url.scheme == "https" and url.hostname and url.username is None
                         and url.port != 0 and "\\" not in value and not re.search(r"\s", value))
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("Enter an HTTPS address with a host and no embedded credentials.")
        if self.kind == "folder" and not Path(value).is_absolute():
            raise ValueError("Choose an absolute folder path.")
        if self.kind == "app" and ("/" in value or not value.endswith(".desktop")):
            raise ValueError("Choose an installed application.")
        if self.kind == "note" and len(value) > 180:
            raise ValueError("Keep the notification under 181 characters.")


@dataclass(frozen=True)
class Workflow:
    card: str
    name: str
    steps: tuple[Step, ...]
    enabled: bool = True

    def validate(self):
        if not is_card(self.card):
            raise ValueError("Pair a card first.")
        if not clean(self.name, 64):
            raise ValueError("Give this workflow a name of 1 to 64 characters.")
        if not 1 <= len(self.steps) <= MAX_STEPS:
            raise ValueError(f"Choose between 1 and {MAX_STEPS} actions.")
        for step in self.steps:
            step.validate()


def data_directory():
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "nfc-workflows"


class Store:
    """The GUI owns this connection. The helper receives only the comparison key."""

    def __init__(self, directory=None):
        directory = directory or data_directory()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink() or directory.stat().st_uid != os.getuid():
            raise PermissionError("Unsafe NFC Workflows data directory")
        directory.chmod(0o700)
        path = directory / "workflows.sqlite3"
        if path.is_symlink():
            raise PermissionError("Unsafe NFC Workflows database path")
        self.db = sqlite3.connect(path, timeout=2)
        try:
            path.chmod(0o600)
            self._initialize()
        except Exception:
            self.db.close()
            raise

    def _initialize(self):
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (
                name TEXT PRIMARY KEY, value BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS workflows (
                card TEXT PRIMARY KEY, name TEXT NOT NULL,
                steps TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
            );
        """)
        row = self.db.execute("SELECT value FROM settings WHERE name='key'").fetchone()
        if row is None:
            if self.db.execute("SELECT 1 FROM workflows LIMIT 1").fetchone():
                raise ValueError("Missing comparison key. Restore the original database.")
            with self.db:
                self.db.execute("INSERT INTO settings VALUES ('key', ?)", (os.urandom(32),))
            row = self.db.execute("SELECT value FROM settings WHERE name='key'").fetchone()
        self.key = row[0]
        if not isinstance(self.key, bytes) or len(self.key) != 32:
            raise ValueError("Invalid card key. Restore the original database.")

    @property
    def zoom(self):
        row = self.db.execute("SELECT value FROM settings WHERE name='zoom'").fetchone()
        return row[0] if row and row[0] in range(80, 141, 10) else 100

    def set_zoom(self, percent):
        if percent not in range(80, 141, 10):
            raise ValueError("Invalid text size")
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('zoom', ?)", (percent,))

    @property
    def paused(self):
        row = self.db.execute("SELECT value FROM settings WHERE name='paused'").fetchone()
        return bool(row and row[0])

    def set_paused(self, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('paused', ?)", (int(value),))

    def all(self):
        results = {}
        query = "SELECT card, name, steps, enabled FROM workflows ORDER BY name COLLATE NOCASE"
        for card, name, data, enabled in self.db.execute(query):
            steps = tuple(Step(*pair) for pair in json.loads(data))
            workflow = Workflow(card, name, steps, bool(enabled))
            workflow.validate()
            results[card] = workflow
        return results

    def save(self, workflow, *, original=None):
        workflow.validate()
        steps = json.dumps([(s.kind, s.target) for s in workflow.steps])
        values = (workflow.card, workflow.name, steps, workflow.enabled)
        try:
            with self.db:
                if original is None:
                    self.db.execute("INSERT INTO workflows VALUES (?, ?, ?, ?)", values)
                else:
                    result = self.db.execute(
                        "UPDATE workflows SET card=?, name=?, steps=?, enabled=? WHERE card=?",
                        (*values, original))
                    if not result.rowcount:
                        raise ValueError("This workflow no longer exists.")
        except sqlite3.IntegrityError as exc:
            raise ValueError("This card already has a workflow. Edit its assignment instead.") from exc

    def remove(self, card):
        with self.db:
            self.db.execute("DELETE FROM workflows WHERE card=?", (card,))

    def close(self):
        self.db.close()


class TapGate:
    """Filter presentation edges independently of editor, pause and busy states."""

    def __init__(self):
        self.ready_at = None
        self.held = None
        self.released = {}

    def ready(self, now):
        # Suppress a card left on the reader at startup until it is lifted.
        self.ready_at = now + 1.0
        self.held = None
        self.released.clear()

    def lost(self, now):
        if self.held is not None:
            self.released[self.held] = now
            self.held = None

    def present(self, card, now):
        if self.held == card:
            return False
        self.lost(now)
        self.held = card
        self.released = {k: t for k, t in self.released.items() if now - t < 0.65}
        return self.ready_at is not None and now >= self.ready_at and card not in self.released


class Pairing:
    """Require two matching presentations separated by an actual release event."""

    def __init__(self):
        self.first = None
        self.released = False
        self.card = None

    def lift(self):
        if self.first:
            self.released = True

    def tap(self, label, assigned):
        if self.card:
            return "Paired. Save to apply your changes."
        if not is_card(label) or label in assigned:
            self.first = None
            self.released = False
            if label in assigned:
                return f'Already assigned to “{assigned[label].name}”. Try another trigger.'
            return UNSUPPORTED.get(label, "Unsupported card.")
        if self.first is None:
            self.first = label
            return "First tap recorded. Lift away and wait for the next prompt."
        if not self.released or self.first != label:
            self.first = None
            self.released = False
            return "Taps did not match. Lift away and try again."
        self.card = label
        return "Paired. Save to apply your changes."
