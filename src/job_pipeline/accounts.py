"""Small local account store for the UI.

Accounts are deliberately local to the job-pipeline project.  Passwords are never stored in
plain text; browser sessions live only for the lifetime of the UI server.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
from pathlib import Path


class AccountError(ValueError):
    """An account cannot be created or authenticated."""


def _write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(value, out, indent=2)
            out.write("\n")
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


class Accounts:
    """Project-local users, keyed by normalised email address."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _read(self) -> dict:
        if not self.path.exists():
            return {"version": 1, "users": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise AccountError(f"can't read accounts: {e}") from None
        if not isinstance(data, dict) or not isinstance(data.get("users"), dict):
            raise AccountError("can't read accounts: invalid account store")
        return data

    @staticmethod
    def _email(value: object) -> str:
        email = str(value or "").strip().lower()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            raise AccountError("enter a valid email address")
        return email

    @staticmethod
    def _password(value: object) -> str:
        password = value if isinstance(value, str) else ""
        if len(password) < 10:
            raise AccountError("password must be at least 10 characters")
        return password

    @staticmethod
    def _hash(password: str, salt: bytes | None = None) -> str:
        salt = salt or secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 600_000)
        return base64.b64encode(salt + digest).decode("ascii")

    @staticmethod
    def _matches(password: str, stored: object) -> bool:
        try:
            raw = base64.b64decode(str(stored), validate=True)
            salt, digest = raw[:16], raw[16:]
            actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 600_000)
            return len(salt) == 16 and hmac.compare_digest(actual, digest)
        except (ValueError, TypeError):
            return False

    def create(self, email: object, password: object) -> dict:
        email, password = self._email(email), self._password(password)
        data = self._read()
        if email in data["users"]:
            raise AccountError("an account with that email already exists")
        user = {"id": secrets.token_urlsafe(18), "email": email, "password": self._hash(password)}
        data["users"][email] = user
        _write(self.path, data)
        return {"id": user["id"], "email": user["email"]}

    def authenticate(self, email: object, password: object) -> dict:
        email = self._email(email)
        user = self._read()["users"].get(email)
        given = password if isinstance(password, str) else ""
        if not isinstance(user, dict) or not self._matches(given, user.get("password")):
            raise AccountError("email or password is incorrect")
        return {"id": str(user["id"]), "email": email}
