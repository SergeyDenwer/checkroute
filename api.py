"""
HTTP API of the CheckRoute backend (iPhone app + Telegram Mini App).

    uvicorn api:app --host 127.0.0.1 --port 8787

Login:
  • app — Google: POST /api/auth/google {id_token} → {token};
    then the header Authorization: Bearer <token>
  • Mini App — header X-Telegram-Init-Data (signature verified with the bot token)

Environment variables:
  GOOGLE_CLIENT_IDS   — comma-separated OAuth client ids (iOS etc.) — accepted aud values
  ALLOWED_EMAILS      — comma-separated; Google login is allowed only for these
  TELEGRAM_BOT_TOKEN  — for verifying Mini App initData (optional)
  ALLOWED_USER_IDS    — comma-separated Telegram ids; if set, only these are let in
  API_DEV_NO_AUTH=1   — disable auth checks (local debugging only)
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from urllib.parse import parse_qsl

from datetime import datetime

import requests
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import analysis_store
import jobs
import komoot
import pipeline
import push
import ride_weather
import route_library
import sessions

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("checkroute.api")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
ALLOWED_USER_IDS = {int(x) for x in os.getenv("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x}
DEV_NO_AUTH = os.getenv("API_DEV_NO_AUTH") == "1"
GOOGLE_CLIENT_IDS = {x for x in os.getenv("GOOGLE_CLIENT_IDS", "").replace(" ", "").split(",") if x}
ALLOWED_EMAILS = {x.lower() for x in os.getenv("ALLOWED_EMAILS", "").replace(" ", "").split(",") if x}
MAX_GPX_BYTES = 20 * 1024 * 1024
INIT_DATA_MAX_AGE_S = 7 * 24 * 3600
WEBAPP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp")


def verify_init_data(init_data: str, bot_token: str, now: float | None = None) -> dict | None:
    """Verify the Telegram WebApp initData signature. Returns user or None.
    https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app"""
    if not init_data or not bot_token:
        return None
    fields = dict(parse_qsl(init_data, keep_blank_values=True))
    received = fields.pop("hash", None)
    if not received:
        return None
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        if (now or time.time()) - int(fields.get("auth_date", "0")) > INIT_DATA_MAX_AGE_S:
            return None
        return json.loads(fields.get("user", "{}"))
    except ValueError:
        return None


def require_user(authorization: str = Header(default=""),
                 x_telegram_init_data: str = Header(default="")) -> dict:
    """The request's user: {"key": stable key, …}. key is used for jobs and pushes."""
    if DEV_NO_AUTH:
        return {"key": "dev", "name": "dev"}
    if authorization.startswith("Bearer "):
        sess = sessions.check(authorization[7:].strip())
        if sess is None:
            raise HTTPException(status_code=401, detail="Сессия истекла, войди заново")
        return {"key": sess["email"], "email": sess["email"], "name": sess.get("name", "")}
    user = verify_init_data(x_telegram_init_data, BOT_TOKEN)
    if user is None:
        raise HTTPException(status_code=401, detail="Нужно войти")
    uid = user.get("id")
    if ALLOWED_USER_IDS and uid not in ALLOWED_USER_IDS:
        logger.warning("Access denied: user id=%s (@%s)", uid, user.get("username", ""))
        raise HTTPException(status_code=403, detail="Нет доступа")
    if not ALLOWED_USER_IDS:
        logger.warning("Unrestricted access: user id=%s (@%s) — set ALLOWED_USER_IDS",
                       uid, user.get("username", ""))
    return {"key": f"tg:{uid}", "name": user.get("first_name", "")}


app = FastAPI(title="CheckRoute API", docs_url=None, redoc_url=None, openapi_url=None)

# routes saved before gravel / paved kinds existed
try:
    route_library.backfill_kinds()
except Exception:
    logging.getLogger(__name__).exception("backfill kinds")


@app.get("/api/analyses")
def recent_analyses(user: dict = Depends(require_user)):
    return {"items": analysis_store.list_recent()}


@app.get("/api/analyses/{aid}")
def get_analysis(aid: str, user: dict = Depends(require_user)):
    payload = analysis_store.load(aid)
    if payload is None:
        raise HTTPException(status_code=404, detail="Анализ не найден")
    return JSONResponse(payload, headers={"Cache-Control": "private, max-age=3600"})


_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _komoot_speed(route: dict, fetch: bool = True):
    """Planned Komoot speed of a saved route, fetched once and cached in the library.
    fetch=False — only the cached value (for /api/library: no network inside the list)."""
    if not route.get("komoot"):
        return None
    if "komoot_speed" not in route and fetch:
        route = route_library.update(route["id"], komoot_speed=komoot.fetch_speed(route["komoot"])) or route
    return route.get("komoot_speed")


def _ride_settings(route, fetch: bool = True):
    """Start, speed, speed source and Komoot speed of a saved route (or the defaults):
    saved settings → Komoot's planned speed → 09:00 / 18 km/h."""
    k_speed = _komoot_speed(route, fetch) if route else None
    start = (route or {}).get("ride_start") or ride_weather.DEFAULT_START
    if (route or {}).get("ride_speed"):
        return start, route["ride_speed"], "user", k_speed
    if k_speed:
        return start, k_speed, "komoot", k_speed
    return start, ride_weather.DEFAULT_SPEED_KMH, "default", k_speed


# Road day squares. Computed by one background thread, one route at a time: computing them
# inside /api/library ran 7 routes per request, several requests in parallel, and got the
# API OOM-killed on the 1 GB droplet. The list only reads what is ready.
ROAD_DAYS_TTL_S = 1800
_road_days_cache: dict = {}        # route id → (key, computed at, days)
_road_days_queue: dict = {}        # route id → (key, route, aid) waiting to be computed
_road_days_lock = threading.Lock()
_road_days_wake = threading.Event()


def _road_days_worker():
    while True:
        _road_days_wake.wait()
        with _road_days_lock:
            if not _road_days_queue:
                _road_days_wake.clear()
                continue
            rid, (key, route, aid) = next(iter(_road_days_queue.items()))
            del _road_days_queue[rid]
        # the whole body under try: an exception must not kill the only worker thread
        try:
            start, speed, _, _ = _ride_settings(route)
            payload = analysis_store.load(aid)
            days = ride_weather.road_days(payload, start, float(speed)) if payload else None
        except Exception as e:
            logger.warning("road days %s: %r", route.get("name"), e)
            days = None
        with _road_days_lock:
            if days is None and rid in _road_days_cache:
                # keep the last good squares; retry after the TTL
                old_key, _, old_days = _road_days_cache[rid]
                _road_days_cache[rid] = (old_key, time.time(), old_days)
            else:
                _road_days_cache[rid] = (key, time.time(), days)


threading.Thread(target=_road_days_worker, name="road-days", daemon=True).start()


def _road_days(route: dict):
    """The latest road day squares of a route (possibly a bit stale, None until the first
    computation); queues a recomputation when they are old or the route settings changed."""
    start, speed, _, _ = _ride_settings(route, fetch=False)
    key = (route.get("last_aid"), start, float(speed))
    with _road_days_lock:
        got = _road_days_cache.get(route["id"])
        if not got or got[0] != key or time.time() - got[1] > ROAD_DAYS_TTL_S:
            _road_days_queue[route["id"]] = (key, dict(route), route.get("last_aid"))
            _road_days_wake.set()
        # days of another analysis / other settings are still better than nothing for a while
        return got[2] if got else None


@app.get("/api/analyses/{aid}/ride")
def get_ride(aid: str, date: str, start: str | None = None, speed: float | None = None,
             rid: str | None = None, user: dict = Depends(require_user)):
    """Weather at each checkpoint at the time the rider gets there.
    start / speed default to the saved route settings, then Komoot's planned speed,
    then 09:00 and 18 km/h. Not cached by the client: the forecast changes hourly."""
    payload = analysis_store.load(aid)
    if payload is None:
        raise HTTPException(status_code=404, detail="Анализ не найден")
    route = route_library.get(rid) if rid else None
    r_start, r_speed, source, k_speed = _ride_settings(route)
    start = start or r_start
    if not _HHMM.match(start):
        raise HTTPException(status_code=400, detail="Время старта — ЧЧ:ММ")
    if speed is None:
        speed = r_speed
    else:
        source = "param"
    if not 3 <= speed <= 60:
        raise HTTPException(status_code=400, detail="Скорость — от 3 до 60 км/ч")
    try:
        datetime.fromisoformat(date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Дата — ГГГГ-ММ-ДД")
    try:
        res = ride_weather.ride_forecast(payload, date, start, float(speed))
    except pipeline.WeatherLimitError as e:
        raise HTTPException(status_code=503, detail=e.user_message())
    return {**res, "speed_source": source, "komoot_speed": k_speed}


# ── Login ─────────────────────────────────────────────────────────────────────

class GoogleLogin(BaseModel):
    id_token: str


def verify_google_id_token(token: str) -> dict:
    """Verify a Google ID token via tokeninfo (only at login — our own session afterwards)."""
    try:
        r = requests.get("https://oauth2.googleapis.com/tokeninfo", params={"id_token": token}, timeout=10)
    except requests.RequestException:
        raise HTTPException(status_code=502, detail="Google не ответил, попробуй ещё раз")
    if r.status_code != 200:
        raise HTTPException(status_code=401, detail="Недействительный вход Google")
    info = r.json()
    if info.get("aud") not in GOOGLE_CLIENT_IDS:
        logger.warning("Google login: foreign aud %s", info.get("aud"))
        raise HTTPException(status_code=401, detail="Недействительный вход Google")
    if info.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        raise HTTPException(status_code=401, detail="Недействительный вход Google")
    if str(info.get("email_verified")).lower() != "true":
        raise HTTPException(status_code=401, detail="Email в Google не подтверждён")
    return info


@app.post("/api/auth/google")
def auth_google(body: GoogleLogin):
    info = verify_google_id_token(body.id_token)
    email = info["email"].lower()
    if not ALLOWED_EMAILS or email not in ALLOWED_EMAILS:
        logger.warning("Google login: denied %s", email)
        raise HTTPException(status_code=403, detail="Нет доступа для этого аккаунта")
    token = sessions.create(email, info.get("name", ""))
    logger.info("Google login: %s", email)
    return {"token": token, "email": email, "name": info.get("name", "")}


@app.post("/api/auth/logout")
def auth_logout(authorization: str = Header(default="")):
    if authorization.startswith("Bearer "):
        sessions.revoke(authorization[7:].strip())
    return {"ok": True}


@app.get("/api/me")
def me(user: dict = Depends(require_user)):
    return {k: v for k, v in user.items() if k != "key"}


# ── Push ─────────────────────────────────────────────────────────────────────

class Device(BaseModel):
    token: str


@app.post("/api/devices")
def device_register(body: Device, user: dict = Depends(require_user)):
    if not push.valid_token(body.token):
        raise HTTPException(status_code=400, detail="Неверный push-токен")
    push.register(user["key"], body.token)
    return {"ok": True}


@app.delete("/api/devices")
def device_unregister(body: Device, user: dict = Depends(require_user)):
    push.unregister(body.token)
    return {"ok": True}


# ── Analysis ───────────────────────────────────────────────────────────────────

class KomootImport(BaseModel):
    url: str
    save: bool = True
    name: str = ""


@app.post("/api/analyze/komoot")
def analyze_komoot(body: KomootImport, user: dict = Depends(require_user)):
    """Komoot tour link → background analysis job. Responds with the job (see /api/jobs/{id})."""
    try:
        tour = komoot.fetch_tour(body.url)
    except komoot.KomootError as e:
        raise HTTPException(status_code=422, detail=str(e))
    path = jobs.temp_gpx_path()
    komoot.write_gpx(tour, path)
    job = jobs.submit_analysis(user["key"], path, (body.name or tour["name"]).strip()[:120],
                               save=body.save, komoot=tour["url"])
    return jobs.public(job)


@app.post("/api/analyze/gpx")
def analyze_gpx(file: UploadFile = File(...), name: str = Form(""), save: bool = Form(False),
                user: dict = Depends(require_user)):
    """GPX file → background analysis job."""
    path = jobs.stash_upload(file.file)
    if os.path.getsize(path) > MAX_GPX_BYTES:
        os.unlink(path)
        raise HTTPException(status_code=413, detail="Файл больше 20 МБ")
    title = (name or os.path.splitext(file.filename or "")[0] or "Маршрут").strip()[:120]
    job = jobs.submit_analysis(user["key"], path, title, save=save)
    return jobs.public(job)


@app.get("/api/jobs")
def jobs_active(user: dict = Depends(require_user)):
    return {"items": [jobs.public(j) for j in jobs.active(user["key"])]}


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str, user: dict = Depends(require_user)):
    job = jobs.get(job_id)
    if job is None or job["user"] != user["key"]:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return jobs.public(job)


# ── My routes ─────────────────────────────────────────────────────────────

def _aware(ts: str | None) -> str | None:
    """Naive server time → ISO with timezone, so the client can display it in its own zone."""
    return datetime.fromisoformat(ts).astimezone().isoformat() if ts else None


@app.get("/api/library")
def library(user: dict = Depends(require_user)):
    """"My routes" with per-day verdicts from the latest analysis, plus the active limit."""
    items = []
    routes = route_library.list_routes()
    for r in routes:
        p = analysis_store.load(r["last_aid"]) if r.get("last_aid") else None
        items.append({
            "id": r["id"],
            "name": r["name"],
            "komoot": r.get("komoot", ""),
            "aid": r.get("last_aid") if p else None,
            "analyzed_at": _aware(r.get("analyzed_at")) if p else None,
            "fresh": bool(p) and pipeline.is_fresh(r, payload=p),
            "archived": bool(r.get("archived")),
            "archived_at": _aware(r.get("archived_at")),
            "length_km": p.get("length_km") if p else None,
            "ground_share": analysis_store.ground_share(p) if p else None,
            "kind": route_library.kind_of(r),
            "days": [{"date": d["date"], "label": d["label"], "level": d["level"]}
                     for d in p["days"]] if p else [],
            # road routes: share of the ride on wet asphalt / in the rain per day
            "road_days": _road_days(r) if p and route_library.kind_of(r) == "paved" and not r.get("archived") else None,
        })
    return {"items": items, "active": route_library.active_count(routes),
            "active_by_kind": {k: route_library.active_count(routes, k) for k in route_library.KINDS},
            "max_active": route_library.MAX_ACTIVE}


class LibraryAdd(BaseModel):
    aid: str
    name: str = ""


@app.post("/api/library")
def library_add(body: LibraryAdd, user: dict = Depends(require_user)):
    """Add an already analyzed GPX to "my routes" (by analysis id)."""
    payload = analysis_store.load(body.aid)
    path = route_library.upload_path(body.aid)
    if payload is None or not path:
        raise HTTPException(status_code=404, detail="Анализ или GPX уже не сохранён — загрузи заново")
    existing = route_library.find_by_aid(body.aid)
    if existing:
        return existing
    item = route_library.add((body.name or payload["route_name"]).strip()[:120], path,
                             kind=analysis_store.route_kind(payload))
    route_library.set_analysis(item["id"], body.aid)
    return route_library.get(item["id"])


class LibraryPatch(BaseModel):
    name: str | None = None
    archived: bool | None = None
    ride_start: str | None = None      # "HH:MM"
    ride_speed: float | None = None    # km/h; explicit null → back to Komoot / default


@app.patch("/api/library/{rid}")
def library_update(rid: str, body: LibraryPatch, user: dict = Depends(require_user)):
    """Rename, move to / from the archive, ride settings (start time, average speed)."""
    if route_library.get(rid) is None:
        raise HTTPException(status_code=404, detail="Маршрут не найден")
    if body.name is not None:
        name = body.name.strip()[:120]
        if not name:
            raise HTTPException(status_code=400, detail="Пустое название")
        route_library.rename(rid, name)
    if body.archived is not None:
        try:
            route_library.set_archived(rid, body.archived)
        except route_library.ActiveLimitError as e:
            tab = "шоссейных" if e.kind == "paved" else "гревел-"
            raise HTTPException(
                status_code=409,
                detail=f"Активных {tab} маршрутов уже {route_library.MAX_ACTIVE} — сначала отправь в архив другой")
    if body.ride_start is not None:
        if not _HHMM.match(body.ride_start):
            raise HTTPException(status_code=400, detail="Время старта — ЧЧ:ММ")
        route_library.update(rid, ride_start=body.ride_start)
    if "ride_speed" in body.model_fields_set:
        if body.ride_speed is not None and not 3 <= body.ride_speed <= 60:
            raise HTTPException(status_code=400, detail="Скорость — от 3 до 60 км/ч")
        route_library.update(rid, ride_speed=body.ride_speed)
    return route_library.get(rid)


@app.delete("/api/library/{rid}")
def library_remove(rid: str, user: dict = Depends(require_user)):
    if not route_library.remove(rid):
        raise HTTPException(status_code=404, detail="Маршрут не найден")
    return {"ok": True}


class Refresh(BaseModel):
    route_id: str | None = None
    force: bool = False
    kind: str | None = None     # "gravel" / "paved": only active routes of that tab


@app.post("/api/library/refresh")
def library_refresh(body: Refresh, user: dict = Depends(require_user)):
    """Recompute stale routes (or a single one) — background job."""
    if body.route_id and route_library.get(body.route_id) is None:
        raise HTTPException(status_code=404, detail="Маршрут не найден")
    if body.kind is not None and body.kind not in route_library.KINDS:
        raise HTTPException(status_code=400, detail="Неизвестный тип маршрутов")
    job = jobs.submit_refresh(user["key"], body.route_id, body.force, body.kind)
    return jobs.public(job)


@app.get("/api/health")
def health():
    return {"ok": True}


# Mini App is a static page; mounted last so that /api/* take precedence
app.mount("/", StaticFiles(directory=WEBAPP_DIR, html=True), name="webapp")
