"""Strava: OAuth connection of a user and import of their saved routes (GPX).

Only on request: the app asks for the list of routes and imports one; nothing is synced
in the background. Tokens are stored per user in data/strava.json (mode 600) and refreshed
when they expire. STRAVA_CLIENT_ID / STRAVA_CLIENT_SECRET come from the environment.

Flow: the app gets an authorize URL with a one-time state (tied to the user), opens it in an
auth session; Strava redirects to /api/strava/callback on this server, which exchanges the
code for tokens and redirects to checkroute://strava, closing the session.
"""

import json
import logging
import os
import secrets
import threading
import time
from urllib.parse import urlencode

import requests

logger = logging.getLogger(__name__)

CLIENT_ID = os.getenv("STRAVA_CLIENT_ID", "")
CLIENT_SECRET = os.getenv("STRAVA_CLIENT_SECRET", "")
PUBLIC_URL = os.getenv("PUBLIC_URL", "https://164-92-129-114.sslip.io")
APP_RETURN = "checkroute://strava"

AUTHORIZE_URL = "https://www.strava.com/oauth/mobile/authorize"
TOKEN_URL = "https://www.strava.com/oauth/token"
DEAUTH_URL = "https://www.strava.com/oauth/deauthorize"
API = "https://www.strava.com/api/v3"
SCOPE = "read,read_all"          # read_all: private routes too
STATE_TTL_S = 600

DATA_DIR = os.getenv("DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
PATH = os.path.join(DATA_DIR, "strava.json")

_lock = threading.Lock()
_states: dict = {}               # state → (user key, created at)


class StravaError(Exception):
    """A user-facing error (Russian text)."""


def configured() -> bool:
    return bool(CLIENT_ID and CLIENT_SECRET)


def _load() -> dict:
    try:
        with open(PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, PATH)


def status(user: str) -> dict:
    t = _load().get(user)
    return {"configured": configured(), "connected": bool(t),
            "athlete": t.get("athlete_name") if t else None}


def authorize_url(user: str) -> str:
    if not configured():
        raise StravaError("Strava не настроена на сервере")
    state = secrets.token_urlsafe(24)
    now = time.time()
    with _lock:
        for k in [k for k, (_, t) in _states.items() if now - t > STATE_TTL_S]:
            del _states[k]
        _states[state] = (user, now)
    return AUTHORIZE_URL + "?" + urlencode({
        "client_id": CLIENT_ID, "redirect_uri": f"{PUBLIC_URL}/api/strava/callback",
        "response_type": "code", "approval_prompt": "auto", "scope": SCOPE, "state": state,
    })


def complete(state: str, code: str, scope: str) -> None:
    """Exchange the authorization code for tokens of the user who started the flow."""
    with _lock:
        got = _states.pop(state, None)
    if not got or time.time() - got[1] > STATE_TTL_S:
        raise StravaError("Ссылка входа устарела, попробуй ещё раз")
    if "read_all" not in (scope or ""):
        raise StravaError("Без доступа к приватным маршрутам импорт не заработает — разреши его при входе")
    r = requests.post(TOKEN_URL, data={"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
                                       "code": code, "grant_type": "authorization_code"}, timeout=20)
    if r.status_code != 200:
        logger.warning("strava token exchange: HTTP %s", r.status_code)
        raise StravaError("Strava не приняла вход, попробуй ещё раз")
    _store(got[0], r.json())


def _store(user: str, tok: dict) -> None:
    with _lock:
        data = _load()
        old = data.get(user, {})
        ath = tok.get("athlete") or {}
        data[user] = {
            "access_token": tok["access_token"], "refresh_token": tok["refresh_token"],
            "expires_at": tok["expires_at"],
            "athlete_id": ath.get("id", old.get("athlete_id")),
            "athlete_name": " ".join(x for x in (ath.get("firstname"), ath.get("lastname")) if x) or old.get("athlete_name"),
        }
        _save(data)


def _token(user: str) -> str:
    t = _load().get(user)
    if not t:
        raise StravaError("Strava не подключена")
    if t["expires_at"] - time.time() > 300:
        return t["access_token"]
    r = requests.post(TOKEN_URL, data={"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
                                       "grant_type": "refresh_token", "refresh_token": t["refresh_token"]}, timeout=20)
    if r.status_code != 200:
        logger.warning("strava refresh: HTTP %s", r.status_code)
        raise StravaError("Доступ к Strava истёк — подключи её заново в профиле")
    _store(user, r.json())
    return r.json()["access_token"]


def _get(user: str, path: str, **params):
    r = requests.get(API + path, params=params, timeout=30,
                     headers={"Authorization": f"Bearer {_token(user)}"})
    if r.status_code == 401:
        raise StravaError("Доступ к Strava отозван — подключи её заново в профиле")
    if r.status_code == 404:
        raise StravaError("Маршрут в Strava не найден")
    if r.status_code == 429:
        raise StravaError("Strava просит подождать — слишком много запросов, попробуй через 15 минут")
    if r.status_code != 200:
        raise StravaError(f"Strava ответила ошибкой {r.status_code}")
    return r


def disconnect(user: str) -> None:
    with _lock:
        data = _load()
        t = data.pop(user, None)
        _save(data)
    if t:
        try:
            requests.post(DEAUTH_URL, data={"access_token": t["access_token"]}, timeout=10)
        except requests.RequestException:
            pass


SUB_TYPES = {1: "шоссе", 2: "МТБ", 3: "кросс", 4: "трейл", 5: "смешанный"}


def routes(user: str) -> list:
    """The user's bike routes, newest first (up to 200)."""
    athlete = _load().get(user, {}).get("athlete_id")
    out = []
    for page in range(1, 5):
        batch = _get(user, f"/athletes/{athlete}/routes", page=page, per_page=50).json()
        for r in batch:
            if r.get("type") != 1:          # 1 — ride, 2 — run
                continue
            km = (r.get("distance") or 0) / 1000
            t = r.get("estimated_moving_time") or 0
            out.append({
                "id": r.get("id_str") or str(r["id"]),     # ids exceed JS integers
                "name": r.get("name") or "Маршрут",
                "km": round(km, 1),
                "climb": round(r.get("elevation_gain") or 0),
                "sub_type": SUB_TYPES.get(r.get("sub_type")),
                "private": bool(r.get("private")),
                "starred": bool(r.get("starred")),
                "speed": round(km / (t / 3600), 1) if t and km else None,
                "updated_at": r.get("updated_at"),
            })
        if len(batch) < 50:
            break
    return sorted(out, key=lambda r: r["updated_at"] or "", reverse=True)


def route_gpx(user: str, route_id: str, path: str) -> dict:
    """Download a route's GPX to path; returns {"name", "url", "speed"}."""
    if not route_id.isdigit():
        raise StravaError("Неверный маршрут")
    meta = _get(user, f"/routes/{route_id}").json()
    gpx = _get(user, f"/routes/{route_id}/export_gpx")
    with open(path, "wb") as fh:
        fh.write(gpx.content)
    km = (meta.get("distance") or 0) / 1000
    t = meta.get("estimated_moving_time") or 0
    return {"name": meta.get("name") or "Маршрут Strava",
            "url": f"https://www.strava.com/routes/{route_id}",
            "speed": round(km / (t / 3600), 1) if t and km else None}

