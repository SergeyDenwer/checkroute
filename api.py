"""
HTTP API бэкенда CheckRoute (приложение для iPhone + Telegram Mini App).

    uvicorn api:app --host 127.0.0.1 --port 8787

Вход:
  • приложение — Google: POST /api/auth/google {id_token} → {token};
    дальше заголовок Authorization: Bearer <token>
  • Mini App — заголовок X-Telegram-Init-Data (подпись проверяется токеном бота)

Переменные окружения:
  GOOGLE_CLIENT_IDS   — client id OAuth (iOS и др.) через запятую — допустимые aud
  ALLOWED_EMAILS      — через запятую; вход через Google только для них
  TELEGRAM_BOT_TOKEN  — для проверки initData Mini App (необязательно)
  ALLOWED_USER_IDS    — Telegram id через запятую; если задано, пускаем только их
  API_DEV_NO_AUTH=1   — отключить проверку (только для локальной отладки)
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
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
    """Проверка подписи Telegram WebApp initData. Возвращает user или None.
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
    """Пользователь запроса: {"key": стабильный ключ, …}. key — для задач и пушей."""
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
        logger.warning("Отказ в доступе: user id=%s (@%s)", uid, user.get("username", ""))
        raise HTTPException(status_code=403, detail="Нет доступа")
    if not ALLOWED_USER_IDS:
        logger.warning("Доступ без ограничений: user id=%s (@%s) — задай ALLOWED_USER_IDS",
                       uid, user.get("username", ""))
    return {"key": f"tg:{uid}", "name": user.get("first_name", "")}


app = FastAPI(title="CheckRoute API", docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/api/analyses")
def recent_analyses(user: dict = Depends(require_user)):
    return {"items": analysis_store.list_recent()}


@app.get("/api/analyses/{aid}")
def get_analysis(aid: str, user: dict = Depends(require_user)):
    payload = analysis_store.load(aid)
    if payload is None:
        raise HTTPException(status_code=404, detail="Анализ не найден")
    return JSONResponse(payload, headers={"Cache-Control": "private, max-age=3600"})


# ── Вход ─────────────────────────────────────────────────────────────────────

class GoogleLogin(BaseModel):
    id_token: str


def verify_google_id_token(token: str) -> dict:
    """Проверка ID-токена Google через tokeninfo (только при входе — потом своя сессия)."""
    try:
        r = requests.get("https://oauth2.googleapis.com/tokeninfo", params={"id_token": token}, timeout=10)
    except requests.RequestException:
        raise HTTPException(status_code=502, detail="Google не ответил, попробуй ещё раз")
    if r.status_code != 200:
        raise HTTPException(status_code=401, detail="Недействительный вход Google")
    info = r.json()
    if info.get("aud") not in GOOGLE_CLIENT_IDS:
        logger.warning("Google login: чужой aud %s", info.get("aud"))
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
        logger.warning("Google login: отказ %s", email)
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


# ── Пуши ─────────────────────────────────────────────────────────────────────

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


# ── Анализ ───────────────────────────────────────────────────────────────────

class KomootImport(BaseModel):
    url: str
    save: bool = True
    name: str = ""


@app.post("/api/analyze/komoot")
def analyze_komoot(body: KomootImport, user: dict = Depends(require_user)):
    """Тур Komoot по ссылке → фоновая задача анализа. Ответ — задача (см. /api/jobs/{id})."""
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
    """GPX-файл → фоновая задача анализа."""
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


# ── Мои маршруты ─────────────────────────────────────────────────────────────

def _aware(ts: str | None) -> str | None:
    """Время сервера без пояса → ISO с поясом, чтобы клиент показал его по-своему."""
    return datetime.fromisoformat(ts).astimezone().isoformat() if ts else None


@app.get("/api/library")
def library(user: dict = Depends(require_user)):
    """«Мои маршруты» с вердиктами по дням из последнего анализа."""
    items = []
    for r in route_library.list_routes():
        p = analysis_store.load(r["last_aid"]) if r.get("last_aid") else None
        items.append({
            "id": r["id"],
            "name": r["name"],
            "komoot": r.get("komoot", ""),
            "aid": r.get("last_aid") if p else None,
            "analyzed_at": _aware(r.get("analyzed_at")) if p else None,
            "fresh": bool(p) and pipeline.is_fresh(r),
            "length_km": p.get("length_km") if p else None,
            "days": [{"date": d["date"], "label": d["label"], "level": d["level"]}
                     for d in p["days"]] if p else [],
        })
    return {"items": items}


class LibraryAdd(BaseModel):
    aid: str
    name: str = ""


@app.post("/api/library")
def library_add(body: LibraryAdd, user: dict = Depends(require_user)):
    """Добавить в «мои маршруты» уже посчитанный GPX (по id анализа)."""
    payload = analysis_store.load(body.aid)
    path = route_library.upload_path(body.aid)
    if payload is None or not path:
        raise HTTPException(status_code=404, detail="Анализ или GPX уже не сохранён — загрузи заново")
    existing = route_library.find_by_aid(body.aid)
    if existing:
        return existing
    item = route_library.add((body.name or payload["route_name"]).strip()[:120], path)
    route_library.set_analysis(item["id"], body.aid)
    return route_library.get(item["id"])


class LibraryPatch(BaseModel):
    name: str


@app.patch("/api/library/{rid}")
def library_rename(rid: str, body: LibraryPatch, user: dict = Depends(require_user)):
    name = body.name.strip()[:120]
    if not name:
        raise HTTPException(status_code=400, detail="Пустое название")
    item = route_library.rename(rid, name)
    if item is None:
        raise HTTPException(status_code=404, detail="Маршрут не найден")
    return item


@app.delete("/api/library/{rid}")
def library_remove(rid: str, user: dict = Depends(require_user)):
    if not route_library.remove(rid):
        raise HTTPException(status_code=404, detail="Маршрут не найден")
    return {"ok": True}


class Refresh(BaseModel):
    route_id: str | None = None
    force: bool = False


@app.post("/api/library/refresh")
def library_refresh(body: Refresh, user: dict = Depends(require_user)):
    """Пересчитать устаревшие маршруты (или один) — фоновая задача."""
    if body.route_id and route_library.get(body.route_id) is None:
        raise HTTPException(status_code=404, detail="Маршрут не найден")
    job = jobs.submit_refresh(user["key"], body.route_id, body.force)
    return jobs.public(job)


@app.get("/api/health")
def health():
    return {"ok": True}


# Mini App — статическая страница; монтируем последней, чтобы /api/* имели приоритет
app.mount("/", StaticFiles(directory=WEBAPP_DIR, html=True), name="webapp")
