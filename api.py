"""
HTTP API и раздача Mini App.

    uvicorn api:app --host 127.0.0.1 --port 8787

Читает анализы, которые сохранил бот (cache/analyses), и отдаёт их Mini App.
Каждый запрос к /api/* должен нести заголовок X-Telegram-Init-Data — строку
Telegram.WebApp.initData; подпись проверяется токеном бота, так что данные
видит только тот, кто открыл Mini App из Telegram.

Переменные окружения:
  TELEGRAM_BOT_TOKEN  — обязательно (проверка подписи initData)
  ALLOWED_USER_IDS    — через запятую; если задано, пускаем только их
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

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

import analysis_store
import route_library

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("checkroute.api")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
ALLOWED_USER_IDS = {int(x) for x in os.getenv("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x}
DEV_NO_AUTH = os.getenv("API_DEV_NO_AUTH") == "1"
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


def require_user(x_telegram_init_data: str = Header(default="")) -> dict:
    if DEV_NO_AUTH:
        return {"id": 0, "first_name": "dev"}
    user = verify_init_data(x_telegram_init_data, BOT_TOKEN)
    if user is None:
        raise HTTPException(status_code=401, detail="Открой карту из Telegram")
    uid = user.get("id")
    if ALLOWED_USER_IDS and uid not in ALLOWED_USER_IDS:
        logger.warning("Отказ в доступе: user id=%s (@%s)", uid, user.get("username", ""))
        raise HTTPException(status_code=403, detail="Нет доступа")
    if not ALLOWED_USER_IDS:
        logger.warning("Доступ без ограничений: user id=%s (@%s) — задай ALLOWED_USER_IDS",
                       uid, user.get("username", ""))
    return user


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
            "analyzed_at": r.get("analyzed_at") if p else None,
            "days": [{"date": d["date"], "label": d["label"], "level": d["level"]}
                     for d in p["days"]] if p else [],
        })
    return {"items": items}


@app.delete("/api/library/{rid}")
def library_remove(rid: str, user: dict = Depends(require_user)):
    if not route_library.remove(rid):
        raise HTTPException(status_code=404, detail="Маршрут не найден")
    return {"ok": True}


@app.get("/api/health")
def health():
    return {"ok": True}


# Mini App — статическая страница; монтируем последней, чтобы /api/* имели приоритет
app.mount("/", StaticFiles(directory=WEBAPP_DIR, html=True), name="webapp")
