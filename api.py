"""
HTTP API of the Rideable backend for the iPhone app.

    uvicorn api:app --host 127.0.0.1 --port 8787

Login — Google: POST /api/auth/google {id_token} → {token}; then the header
Authorization: Bearer <token>.

Environment variables:
  GOOGLE_CLIENT_IDS   — comma-separated OAuth client ids (iOS etc.) — accepted aud values
  ALLOWED_EMAILS      — comma-separated; Google login is allowed only for these
  API_DEV_NO_AUTH=1   — disable auth checks (local debugging only)
"""
from __future__ import annotations

import logging
import os
import re

from datetime import datetime

import requests
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel

import analysis_store
import jobs
import komoot
import pipeline
import push
import ride_weather
import route_library
import route_ride
import strava
import sessions

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("rideable.api")

DEV_NO_AUTH = os.getenv("API_DEV_NO_AUTH") == "1"
GOOGLE_CLIENT_IDS = {x for x in os.getenv("GOOGLE_CLIENT_IDS", "").replace(" ", "").split(",") if x}
ALLOWED_EMAILS = {x.lower() for x in os.getenv("ALLOWED_EMAILS", "").replace(" ", "").split(",") if x}


def require_user(authorization: str = Header(default="")) -> dict:
    """The request's user: {"key": stable key, …}. key is used for jobs and pushes."""
    if DEV_NO_AUTH:
        return {"key": "dev", "name": "dev"}
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Нужно войти")
    sess = sessions.check(authorization[7:].strip())
    if sess is None:
        raise HTTPException(status_code=401, detail="Сессия истекла, войди заново")
    return {"key": sess["email"], "email": sess["email"], "name": sess.get("name", "")}


app = FastAPI(title="Rideable API", docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/api/analyses/{aid}")
def get_analysis(aid: str, user: dict = Depends(require_user)):
    payload = analysis_store.load(aid)
    if payload is None:
        raise HTTPException(status_code=404, detail="Анализ не найден")
    # days from today on; age — how old the analysis and its weather are
    out = {**payload, "days": analysis_store.current_days(payload),
           "created_at": _aware(payload.get("created_at")),
           "age": analysis_store.age_level(payload.get("created_at"), analysis_store.route_kind(payload))}
    return JSONResponse(out, headers={"Cache-Control": "private, max-age=600"})


_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


@app.get("/api/analyses/{aid}/ride")
def get_ride(aid: str, date: str, start: str | None = None, speed: float | None = None,
             stops: str | None = None, rid: str | None = None, user: dict = Depends(require_user)):
    """Weather at each checkpoint at the time the rider gets there.
    start / speed default to the saved route settings, then Komoot's planned speed,
    then 09:00 and 18 km/h. Not cached by the client: the forecast changes hourly."""
    payload = analysis_store.load(aid)
    if payload is None:
        raise HTTPException(status_code=404, detail="Анализ не найден")
    route = route_library.get(rid) if rid else None
    r_start, r_speed, source, (plan_speed, plan_source) = route_ride.ride_settings(route)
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
    # stops: "km:min,km:min" ("" — none); default — the saved ones
    try:
        if stops is None:
            stop_list = ride_weather.normalize_stops((route or {}).get("ride_stops"), payload["length_km"])
        else:
            stop_list = ride_weather.normalize_stops(
                [dict(zip(("km", "min"), x.split(":"))) for x in stops.split(",") if x], payload["length_km"])
    except (ValueError, KeyError, TypeError):
        raise HTTPException(status_code=400, detail="Стоянки — км:минуты через запятую")
    try:
        res = ride_weather.ride_forecast(payload, date, start, float(speed), stops=stop_list)
    except pipeline.WeatherLimitError as e:
        raise HTTPException(status_code=503, detail=e.user_message())
    # komoot_speed: the source's planned speed (Komoot or Strava, see plan_source)
    return {**res, "speed_source": source, "komoot_speed": plan_speed, "plan_source": plan_source}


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


# ── Strava ────────────────────────────────────────────────────────────────────

def _strava(fn, *args):
    try:
        return fn(*args)
    except strava.StravaError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except requests.RequestException:
        raise HTTPException(status_code=502, detail="Strava не отвечает, попробуй позже")


@app.get("/api/strava")
def strava_status(user: dict = Depends(require_user)):
    return strava.status(user["key"])


@app.post("/api/strava/connect")
def strava_connect(user: dict = Depends(require_user)):
    """Authorize URL for the app's auth session (one-time state tied to this user)."""
    return {"url": _strava(strava.authorize_url, user["key"])}


@app.get("/api/strava/callback")
def strava_callback(state: str = "", code: str = "", scope: str = "", error: str = ""):
    """Strava redirects the browser here; back to the app with the outcome. No auth header:
    the one-time state identifies the user."""
    from urllib.parse import quote
    if error or not code:
        msg = "Вход в Strava отменён" if error == "access_denied" else "Strava не вернула код входа"
    else:
        try:
            strava.complete(state, code, scope)
            return RedirectResponse(f"{strava.APP_RETURN}?ok=1", status_code=302)
        except strava.StravaError as e:
            msg = str(e)
        except requests.RequestException:
            msg = "Strava не отвечает, попробуй позже"
    return RedirectResponse(f"{strava.APP_RETURN}?error={quote(msg)}", status_code=302)


@app.delete("/api/strava")
def strava_disconnect(user: dict = Depends(require_user)):
    strava.disconnect(user["key"])
    return {"ok": True}


@app.get("/api/strava/activities")
def strava_activities(page: int = 1, user: dict = Depends(require_user)):
    """One page of the user's rides in Strava (one Strava request): {"items", "more"}."""
    return _strava(strava.activities, user["key"], page)


class StravaImport(BaseModel):
    activity_id: str
    save: bool = True


@app.post("/api/analyze/strava")
def analyze_strava(body: StravaImport, user: dict = Depends(require_user)):
    """A Strava ride's track → background analysis job (see /api/jobs/{id})."""
    path = jobs.temp_gpx_path()
    try:
        meta = _strava(strava.activity_gpx, user["key"], body.activity_id, path)
    except HTTPException:
        os.unlink(path)
        raise
    job = jobs.submit_analysis(user["key"], path, meta["name"].strip()[:120], save=body.save,
                               strava=meta["url"], strava_speed=meta["speed"])
    return jobs.public(job)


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
            "strava": r.get("strava", ""),
            "aid": r.get("last_aid") if p else None,
            "analyzed_at": _aware(r.get("analyzed_at")) if p else None,
            "age": analysis_store.age_level(r.get("analyzed_at"), route_library.kind_of(r)) if p else None,
            "archived": bool(r.get("archived")),
            "archived_at": _aware(r.get("archived_at")),
            "length_km": p.get("length_km") if p else None,
            "ground_share": analysis_store.ground_share(p) if p else None,
            "kind": route_library.kind_of(r),
            "days": [{"date": d["date"], "label": d["label"], "level": d["level"]}
                     for d in analysis_store.current_days(p)] if p else [],
            # per day of the ride at the route's start / speed: wet asphalt share (road
            # routes), wind and temperature (both kinds). Stored: computed when the route is
            # analysed and when its ride settings change
            "road_days": [d for d in r["road_days"]
                          if d["date"] >= analysis_store.local_today(p.get("utc_offset_s")).isoformat()]
                         if p and r.get("road_days") and not r.get("archived") else None,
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
    ride_stops: list[dict] | None = None   # [{km, min}]; null or [] → no stops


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
    if "ride_stops" in body.model_fields_set:
        try:
            # the route's length is not stored: bound km by the longest sensible ride
            stop_list = ride_weather.normalize_stops(body.ride_stops, 2000)
        except (ValueError, KeyError, TypeError):
            raise HTTPException(status_code=400, detail="Стоянки — до 10, от 1 минуты до 12 часов")
        route_library.update(rid, ride_stops=stop_list)
    if body.model_fields_set & {"ride_start", "ride_speed", "ride_stops"}:
        route_ride.update_road_days(rid)       # a few seconds, from the saved weather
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

