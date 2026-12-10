"""
Push notifications to the app via the Expo Push Service.

The app (expo-notifications) obtains an ExponentPushToken[...] and registers
it via POST /api/devices. Sending is a single HTTP request to Expo; Expo handles
delivery to APNs itself (the APNs key is uploaded to EAS, not stored on the server).

Devices are stored in data/devices.json: [{token, user, added_at}].
"""

import json
import logging
import os
import threading
from datetime import datetime

import requests

logger = logging.getLogger("checkroute.push")

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
DATA_DIR = os.getenv("DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
DEVICES_PATH = os.path.join(DATA_DIR, "devices.json")
MAX_DEVICES_PER_USER = 5

_lock = threading.Lock()


def _load() -> list:
    try:
        with open(DEVICES_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _save(items: list) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = DEVICES_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DEVICES_PATH)


def valid_token(token: str) -> bool:
    return isinstance(token, str) and token.startswith(("ExponentPushToken[", "ExpoPushToken[")) \
        and token.endswith("]") and len(token) < 200


def register(user: str, token: str) -> None:
    with _lock:
        items = [d for d in _load() if d["token"] != token]
        items.append({"token": token, "user": user,
                      "added_at": datetime.now().isoformat(timespec="seconds")})
        mine = [d for d in items if d["user"] == user]
        if len(mine) > MAX_DEVICES_PER_USER:          # drop a user's oldest tokens
            drop = {d["token"] for d in mine[:-MAX_DEVICES_PER_USER]}
            items = [d for d in items if d["token"] not in drop]
        _save(items)


def unregister(token: str) -> None:
    with _lock:
        _save([d for d in _load() if d["token"] != token])


def notify(user: str, title: str, body: str, data: dict = None) -> None:
    """Send a push to all of the user's devices. Errors are only logged."""
    with _lock:
        tokens = [d["token"] for d in _load() if d["user"] == user]
    if not tokens:
        return
    msgs = [{"to": t, "title": title, "body": body, "data": data or {}, "sound": "default"}
            for t in tokens]
    try:
        r = requests.post(EXPO_PUSH_URL, json=msgs, timeout=15,
                          headers={"Accept": "application/json"})
        res = (r.json() or {}).get("data") or []
        for t, item in zip(tokens, res):
            if item.get("status") == "error":
                logger.warning("push error: %s", item.get("message"))
                if (item.get("details") or {}).get("error") == "DeviceNotRegistered":
                    unregister(t)
    except Exception as e:
        logger.warning("push failed: %s", e)
