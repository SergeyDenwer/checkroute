"""
App sessions: after Google login the server issues its own token.

Only the token's sha256 is stored (data/sessions.json); the token itself lives in Keychain/SecureStore
on the phone. Lifetime is SESSION_DAYS since last use.
"""

import hashlib
import json
import os
import secrets
import threading
import time

DATA_DIR = os.getenv("DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
PATH = os.path.join(DATA_DIR, "sessions.json")
SESSION_DAYS = int(os.getenv("SESSION_DAYS", "180"))
TOUCH_EVERY_S = 3600      # extend at most once an hour, to avoid writing the file on every request

_lock = threading.Lock()


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _load() -> dict:
    try:
        with open(PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(d: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, PATH)


def create(email: str, name: str = "") -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _lock:
        d = {k: v for k, v in _load().items() if now - v["seen"] < SESSION_DAYS * 86400}
        d[_h(token)] = {"email": email, "name": name, "created": now, "seen": now}
        _save(d)
    return token


def check(token: str):
    if not token:
        return None
    now = time.time()
    with _lock:
        d = _load()
        s = d.get(_h(token))
        if s is None or now - s["seen"] > SESSION_DAYS * 86400:
            return None
        if now - s["seen"] > TOUCH_EVERY_S:
            s["seen"] = now
            _save(d)
        return s


def revoke(token: str) -> None:
    with _lock:
        d = _load()
        if d.pop(_h(token), None) is not None:
            _save(d)
