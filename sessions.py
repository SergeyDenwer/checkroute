"""
Сессии приложения: после входа через Google сервер выдаёт свой токен.

Храним только sha256 токена (data/sessions.json), сам токен — в Keychain/SecureStore
на телефоне. Срок — SESSION_DAYS с последнего использования.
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
TOUCH_EVERY_S = 3600      # продлеваем не чаще раза в час, чтобы не писать файл на каждый запрос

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
