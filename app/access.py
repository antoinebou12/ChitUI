"""
Access keys: how a program such as the MCP server signs in without anyone's password.

A key acts for the user who made it, but only on the printing API, not on accounts.
ChitUI keeps a fingerprint of each key, so a copy of the file is of no use to anyone.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path

ALLOWED = ("api", "studio")  # blueprints that accept a key

_lock = threading.Lock()


def _fingerprint(key: str) -> str:
    # The key is 32 random bytes, so unlike a password it cannot be guessed from a plain hash.
    return hashlib.sha256(key.encode()).hexdigest()


class AccessKeys:
    """One key per user."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text("utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _change(self, user_id: str, entry: dict | None) -> None:
        with _lock:
            data = self._read()
            data.pop(user_id, None)
            if entry:
                data[user_id] = entry
            self.path.parent.mkdir(parents=True, exist_ok=True)
            partial = self.path.with_suffix(".part")
            partial.touch(mode=0o600)
            partial.write_text(json.dumps(data), "utf-8")
            os.replace(partial, self.path)

    def create(self, user_id: str) -> str:
        """A new key, replacing any earlier one. This is the only time it can be read."""
        key = f"chitui_{secrets.token_urlsafe(32)}"
        self._change(user_id, {"fingerprint": _fingerprint(key), "created": time.time()})
        return key

    def remove(self, user_id: str) -> None:
        self._change(user_id, None)

    def created(self, user_id: str) -> float | None:
        return self._read().get(user_id, {}).get("created")

    def owner(self, key: str) -> str | None:
        given = _fingerprint(key)
        for user_id, entry in self._read().items():
            if hmac.compare_digest(entry["fingerprint"], given):
                return user_id
        return None
