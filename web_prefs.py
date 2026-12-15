"""Web view settings and profile pictures, shared by every browser that opens the webmailer."""
import json
import os
import re
import threading
from pathlib import Path

KEYS = {"theme", "font", "size", "layout", "sidebar", "split", "controls", "compact", "multi",
        "auto", "showHtml", "remoteImages", "idle"}
IDLE_MINUTES = (5, 15, 30, 60, 120, 240, 480)
AVATAR = "data:image/png;base64,"


def valid(key, value):
    if not isinstance(key, str) or not isinstance(value, str):
        return False
    if key in KEYS:
        return len(value) <= 40
    # An empty picture records that it was removed, so another browser does not bring it back.
    return (key.startswith("avatar.") and len(key) <= 330 and len(value) <= 500_000
            and (not value or value.startswith(AVATAR) and re.fullmatch(r"[A-Za-z0-9+/=]*", value[len(AVATAR):]) is not None))


class Preferences:
    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.lock = threading.Lock()
        self.values = {}
        try:
            stored = json.loads(self.path.read_text(encoding="utf-8")) if self.path else {}
            self.values = {k: v for k, v in stored.items() if valid(k, v)}
        except (OSError, ValueError, AttributeError):
            pass

    def read(self):
        with self.lock:
            return dict(self.values)

    def update(self, changes):
        if not isinstance(changes, dict) or not all(valid(k, v) for k, v in changes.items()):
            raise ValueError
        with self.lock:
            values = dict(self.values, **changes)
            if len(values) > len(KEYS) + 40:
                raise ValueError
            if self.path:
                temporary = self.path.with_name(self.path.name + ".tmp")
                temporary.write_text(json.dumps(values), encoding="utf-8")
                os.replace(temporary, self.path)
            self.values = values
