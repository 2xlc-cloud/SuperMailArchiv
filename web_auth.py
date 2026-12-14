"""Password and device sessions of the webmailer. Only hashes are stored."""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path

ROUNDS = 600_000
REMEMBERED = 90 * 86400  # "Angemeldet bleiben"
BRIEF = 12 * 3600
ATTEMPTS, PAUSE = 5, 60


class Locked(Exception):
    pass


def digest(password, salt, rounds):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), rounds).hex()


def password_record(password):
    salt = secrets.token_hex(16)
    return dict(salt=salt, rounds=ROUNDS, hash=digest(password, salt, ROUNDS))


class Auth:
    def __init__(self, path=None, record=None):
        self.path = Path(path) if path else None
        self.record = record
        self.lock = threading.Lock()
        self.failures = {}
        self.sessions = {}
        try:
            stored = json.loads(self.path.read_text(encoding="utf-8")) if self.path else {}
            self.sessions = {k: (float(v[0]), str(v[1])) for k, v in stored.items()}
        except (OSError, ValueError, TypeError, IndexError, AttributeError):
            pass

    def save(self):
        if self.path:
            temporary = self.path.with_name(self.path.name + ".tmp")
            temporary.write_text(json.dumps(self.sessions), encoding="utf-8")
            os.replace(temporary, self.path)

    def login(self, address, password, remember):
        """A new session token, or None for a wrong password."""
        # One check at a time also slows down guessing from several connections.
        with self.lock:
            count, until = self.failures.get(address, (0, 0))
            if count >= ATTEMPTS and time.monotonic() < until:
                raise Locked
            record = self.record
            if not record or not hmac.compare_digest(
                    digest(password, record["salt"], record["rounds"]), record["hash"]):
                self.failures[address] = (count + 1, time.monotonic() + PAUSE)
                return None
            self.failures.pop(address, None)
            token = secrets.token_urlsafe(32)
            now = time.time()
            self.sessions = {k: v for k, v in self.sessions.items() if v[0] > now}
            # The password hash ties the session to the password it was opened with.
            self.sessions[self.key(token)] = (now + (REMEMBERED if remember else BRIEF), record["hash"])
            self.save()
            return token

    @staticmethod
    def key(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def check(self, token):
        with self.lock:
            expires, password = self.sessions.get(self.key(token), (0, ""))
            return bool(self.record) and password == self.record["hash"] and expires > time.time()

    def logout(self, token):
        with self.lock:
            if self.sessions.pop(self.key(token), None):
                self.save()

    def clear(self):
        with self.lock:
            self.sessions = {}
            self.save()
