"""Local cabin accounts and the person currently logged in on the tablet.

Accounts are stored on the RK3588. The current user lives only in memory, so a
Host restart starts with nobody logged in.
"""

import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import tempfile
from threading import RLock

USER_LIMIT = 1000
_ITERATIONS = 200_000


class AccountError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _ITERATIONS).hex()


def _public(user):
    return {key: user[key] for key in ("user_id", "username", "display_name")}


class AccountStore:
    def __init__(self, directory):
        self.path = directory / "accounts.json" if directory is not None else None
        self.lock = RLock()
        self.users = []
        self.current = None
        if self.path is not None and self.path.exists():
            self.users = json.loads(self.path.read_text(encoding="utf-8"))["users"]

    def _find(self, username):
        return next((user for user in self.users if user["username"] == username), None)

    def _save(self, users):
        if self.path is not None:
            temporary = None
            try:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                fd, temporary = tempfile.mkstemp(dir=self.path.parent)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump({"users": users}, stream, ensure_ascii=False)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path)
                temporary = None
            finally:
                if temporary is not None:
                    Path(temporary).unlink(missing_ok=True)
        self.users = users

    def _verify(self, username, password):
        user = self._find(username)
        if user is None or not hmac.compare_digest(
            user["password_hash"], _hash(password, bytes.fromhex(user["salt"]))
        ):
            raise AccountError("LOGIN_FAILED")
        return user

    def register(self, username, password, display_name):
        with self.lock:
            if self._find(username) is not None:
                raise AccountError("USERNAME_EXISTS")
            if len(self.users) >= USER_LIMIT:
                raise AccountError("USER_LIMIT_EXCEEDED")
            taken = {user["user_id"] for user in self.users}
            user_id = f"user_{secrets.token_hex(4)}"
            while user_id in taken:
                user_id = f"user_{secrets.token_hex(4)}"
            salt = secrets.token_bytes(16)
            user = {
                "user_id": user_id,
                "username": username,
                "display_name": display_name or username,
                "salt": salt.hex(),
                "password_hash": _hash(password, salt),
            }
            self._save(self.users + [user])
            return _public(user)

    def login(self, username, password):
        with self.lock:
            user = _public(self._verify(username, password))
            self.current = user
            return user

    def logout(self):
        with self.lock:
            self.current = None

    def change_password(self, username, old_password, new_password):
        with self.lock:
            user = self._verify(username, old_password)
            salt = secrets.token_bytes(16)
            changed = dict(user, salt=salt.hex(), password_hash=_hash(new_password, salt))
            self._save([changed if item is user else item for item in self.users])

    def current_user(self):
        with self.lock:
            return dict(self.current) if self.current else None


_store = None


def reset(directory):
    global _store
    _store = AccountStore(directory)
    return _store


def store():
    if _store is None:
        from .config import ENGINE_ADAPTER
        from .control_preferences import control_dir

        real = ENGINE_ADAPTER == "real" or "LIGHT_BELT_CONTROL_DIR" in os.environ
        reset(control_dir() if real else None)
    return _store


def current_user():
    """Who the cabin data currently belongs to; ``None`` when nobody is logged in."""
    return store().current_user()
