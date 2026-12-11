"""Strava: OAuth connection of a user and import of their rides (recorded GPS tracks).

Only on request: the app asks for the list of rides and imports one; nothing is synced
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
from typing import Optional
from urllib.parse import urlencode

import requests

import komoot
from geo import haversine_distance

logger = logging.getLogger(__name__)

CLIENT_ID = os.getenv("STRAVA_CLIENT_ID", "")
CLIENT_SECRET = os.getenv("STRAVA_CLIENT_SECRET", "")
PUBLIC_URL = os.getenv("PUBLIC_URL", "https://164-92-129-114.sslip.io")
APP_RETURN = "checkroute://strava"

AUTHORIZE_URL = "https://www.strava.com/oauth/mobile/authorize"
TOKEN_URL = "https://www.strava.com/oauth/token"
DEAUTH_URL = "https://www.strava.com/oauth/deauthorize"
API = "https://www.strava.com/api/v3"
SCOPE = "read,activity:read_all"  # activity:read_all: private rides too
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
    # a connection without access to rides (made for routes import) has to be redone
    t = t if t and "activity:read" in t.get("scope", "") else None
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
    if "activity:read" not in (scope or ""):
        raise StravaError("Без доступа к заездам импорт не заработает — разреши его при входе")
    r = requests.post(TOKEN_URL, data={"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
                                       "code": code, "grant_type": "authorization_code"}, timeout=20)
    if r.status_code != 200:
        logger.warning("strava token exchange: HTTP %s", r.status_code)
        raise StravaError("Strava не приняла вход, попробуй ещё раз")
    _store(got[0], {**r.json(), "scope": scope})


def _store(user: str, tok: dict) -> None:
    with _lock:
        data = _load()
        old = data.get(user, {})
        ath = tok.get("athlete") or {}
        data[user] = {
            "access_token": tok["access_token"], "refresh_token": tok["refresh_token"],
            "expires_at": tok["expires_at"],
            "scope": tok.get("scope", old.get("scope", "")),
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
        raise StravaError("В Strava такого заезда нет")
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


# bike sport types with a GPS track (virtual rides have none)
RIDE_TYPES = {"Ride", "GravelRide", "MountainBikeRide", "EBikeRide", "EMountainBikeRide", "Velomobile", "Handcycle"}
PER_PAGE = 100                   # Strava allows up to 200; one request either way
THIN_M = 10                      # recorded tracks are ~1 point/s: keep points at least this far apart


def _kmh(km: float, seconds) -> Optional[float]:
    return round(km / (seconds / 3600), 1) if seconds and km else None


def activities(user: str, page: int = 1) -> dict:
    """One page of the user's rides with a track, newest first: {"items", "more"}.
    One API request; filtering by type may leave a page shorter than PER_PAGE."""
    batch = _get(user, "/athlete/activities", page=max(1, page), per_page=PER_PAGE).json()
    items = []
    for a in batch:
        if (a.get("sport_type") or a.get("type")) not in RIDE_TYPES or not (a.get("map") or {}).get("summary_polyline"):
            continue
        km = (a.get("distance") or 0) / 1000
        items.append({
            "id": str(a["id"]),
            "name": a.get("name") or "Заезд",
            "km": round(km, 1),
            "climb": round(a.get("total_elevation_gain") or 0),
            "date": (a.get("start_date_local") or "")[:10] or None,
            "type": a.get("sport_type") or a.get("type"),
            "private": bool(a.get("private")),
            "speed": _kmh(km, a.get("moving_time")),
        })
    return {"items": items, "more": len(batch) == PER_PAGE}


def activity_gpx(user: str, activity_id: str, path: str) -> dict:
    """Write a ride's recorded track as GPX to path; returns {"name", "url", "speed"}
    (speed — the ride's average moving speed)."""
    if not activity_id.isdigit():
        raise StravaError("Неверный заезд")
    meta = _get(user, f"/activities/{activity_id}").json()
    streams = _get(user, f"/activities/{activity_id}/streams",
                   keys="latlng,altitude", key_by_type="true").json()
    latlng = (streams.get("latlng") or {}).get("data") or []
    alt = (streams.get("altitude") or {}).get("data") or []
    if len(latlng) < 2:
        raise StravaError("У заезда нет GPS-трека")
    pts, last = [], None
    for i, (lat, lon) in enumerate(latlng):
        if last is None or i == len(latlng) - 1 or haversine_distance(last[0], last[1], lat, lon) * 1000 >= THIN_M:
            pts.append((lat, lon, alt[i] if i < len(alt) else None))
            last = (lat, lon)
    name = meta.get("name") or "Заезд Strava"
    komoot.write_gpx({"name": name, "points": pts}, path)
    return {"name": name, "url": f"https://www.strava.com/activities/{activity_id}",
            "speed": _kmh((meta.get("distance") or 0) / 1000, meta.get("moving_time"))}
