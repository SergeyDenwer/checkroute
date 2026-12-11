"""
Background computation jobs: GPX/Komoot analysis and refresh of "my routes".

Each job runs in its own thread with its own event loop — the computation is partly
synchronous and must not block the API. Job state lives in process memory
(unfinished jobs are lost when the API restarts; the app simply
starts them again). On completion, a push is sent to the user's devices.
"""

import asyncio
import logging
import os
import secrets
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import analysis_store
import komoot as komoot_api
import pipeline
import push
import route_library
from route_result import VERDICT_EMOJI, VERDICT_LABELS
from trail_moisture_v4 import WeatherLimitError

logger = logging.getLogger("checkroute.jobs")

# jobs mostly wait: the heavy part is limited to one at a time in pipeline._analyze_gpx,
# so a queued refresh doesn't starve a GPX import
MAX_PARALLEL_JOBS = int(os.getenv("MAX_PARALLEL_JOBS", "4"))
REFRESH_PARALLEL = int(os.getenv("REFRESH_PARALLEL", "2"))   # routes computed concurrently within one refresh
KEEP_JOBS_S = 24 * 3600
# temporary GPX files live in cache/: under the systemd sandbox /tmp may be read-only
TMP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache", "tmp")

_pool = ThreadPoolExecutor(max_workers=MAX_PARALLEL_JOBS, thread_name_prefix="job")
_jobs: dict = {}
_lock = threading.Lock()
_refresh_lock = threading.Lock()     # one library refresh at a time


def _new(kind: str, user: str, name: str = "") -> dict:
    job = {"id": secrets.token_hex(6), "kind": kind, "user": user, "name": name,
           "status": "queued", "stage": "В очереди", "progress": 0.0,
           "aid": None, "route_id": None, "archived": None, "routes_done": 0, "routes_total": 0,
           "failed": [], "error": None,
           "created_at": time.time(), "finished_at": None}
    with _lock:
        _cleanup()
        _jobs[job["id"]] = job
    return job


def _cleanup():
    old = [k for k, j in _jobs.items() if j["finished_at"] and time.time() - j["finished_at"] > KEEP_JOBS_S]
    for k in old:
        del _jobs[k]


def _update(job: dict, **kw):
    with _lock:
        job.update(kw)


def get(job_id: str) -> Optional[dict]:
    with _lock:
        j = _jobs.get(job_id)
        return dict(j) if j else None


def active(user: str) -> list:
    with _lock:
        return [dict(j) for j in _jobs.values() if j["user"] == user and j["status"] in ("queued", "running")]


def public(job: dict) -> dict:
    return {k: v for k, v in job.items() if k != "user"}


def _finish(job: dict, title: str, body: str, ok: bool):
    _update(job, status="done" if ok else "error", finished_at=time.time(),
            progress=1.0 if ok else job["progress"])
    push.notify(job["user"], title, body, {"job_id": job["id"], "aid": job.get("aid"),
                                          "route_id": job.get("route_id"), "kind": job["kind"]})


def _progress_cb(job: dict, lo: float = 0.0, hi: float = 1.0):
    async def cb(text: str, frac: float = None):
        kw = {"stage": text}
        if frac is not None:
            kw["progress"] = round(lo + (hi - lo) * frac, 3)
        _update(job, **kw)
    return cb


# ── Single GPX analysis ────────────────────────────────────────────────────────

def submit_analysis(user: str, gpx_path: str, name: str, save: bool, komoot: str = "") -> dict:
    """gpx_path is a temporary file; the job takes ownership of it (deletes it after the computation)."""
    job = _new("analyze", user, name)
    _pool.submit(_run_analysis, job, gpx_path, name, save, komoot)
    return job


def _run_analysis(job, gpx_path, name, save, komoot):
    _update(job, status="running", stage="Начинаю")
    try:
        card, err = asyncio.run(pipeline.analyze_gpx(gpx_path, _progress_cb(job), name))
        if err or card is None or card.map_data is None:
            _update(job, error=err or "Не удалось посчитать маршрут")
            _finish(job, f"❌ {name}", job["error"], ok=False)
            return
        payload = analysis_store.build_payload(name, card)
        aid = analysis_store.save(payload)
        route_library.keep_upload(aid, gpx_path)
        route_id = None
        if save:
            item = route_library.add(name, gpx_path, komoot=komoot, kind=analysis_store.route_kind(payload))
            if komoot and "komoot_speed" not in item:
                # here, in the background — not later inside a list request
                item = route_library.update(item["id"], komoot_speed=komoot_api.fetch_speed(komoot)) or item
            route_library.set_analysis(item["id"], aid)
            route_id = item["id"]
            _update(job, archived=bool(item.get("archived")))
        _update(job, aid=aid, route_id=route_id, stage="Готово")
        day = card.map_data.days[0] if card.map_data.days else None
        verdict = VERDICT_LABELS.get(day.level, "") if day else ""
        _finish(job, f"{VERDICT_EMOJI.get(day.level, '') if day else ''} {name}",
                f"Сегодня: {verdict.lower()}" if verdict else "Анализ готов", ok=True)
    except Exception as e:
        logger.exception("analysis job %s", job["id"])
        _update(job, error=_user_error(e))
        _finish(job, f"❌ {name}", job["error"], ok=False)
    finally:
        try:
            os.unlink(gpx_path)
        except OSError:
            pass


# ── Refresh of "my routes" ────────────────────────────────────────────────

KIND_RU = {"gravel": "Гревел", "paved": "Шоссе"}


def submit_refresh(user: str, route_id: str = None, force: bool = False, kind: str = None) -> dict:
    """Recompute stale active routes of a kind (all kinds if None), or a single route_id;
    force — even fresh ones."""
    name = "" if route_id else KIND_RU.get(kind, "Мои маршруты")
    job = _new("refresh", user, name)
    _pool.submit(_run_refresh, job, route_id, force, kind)
    return job


def _run_refresh(job, route_id, force, kind=None):
    _update(job, status="running", stage="Жду другой пересчёт" if _refresh_lock.locked() else "Начинаю")
    with _refresh_lock:
        try:
            # batch refresh covers active routes only; a single route_id may be archived
            routes = [r for r in route_library.list_routes()
                      if (r["id"] == route_id if route_id else
                          not r.get("archived") and (kind is None or route_library.kind_of(r) == kind))
                      and (force or not pipeline.is_fresh(r))]
            if route_id and routes:
                _update(job, name=routes[0]["name"])
            _update(job, routes_total=len(routes),
                    stage=f"Считаю {len(routes)} маршрутов" if routes else "Всё уже посчитано")
            if routes:
                asyncio.run(_refresh_routes(job, routes))
            failed = job["failed"]
            if job["error"]:
                _finish(job, "⚠️ Пересчёт прерван", job["error"], ok=False)
            elif not routes:
                _update(job, status="done", progress=1.0, finished_at=time.time())   # no push
            else:
                body = f"Посчитано {job['routes_done'] - len(failed)} из {len(routes)}"
                if failed:
                    body += ". Не посчитались: " + ", ".join(failed)
                _finish(job, "📊 Маршруты обновлены" if route_id is None else f"📊 {job['name']}",
                        body, ok=True)
        except Exception as e:
            logger.exception("refresh job %s", job["id"])
            _update(job, error=_user_error(e))
            _finish(job, "⚠️ Пересчёт прерван", job["error"], ok=False)


async def _refresh_routes(job, routes):
    sem = asyncio.Semaphore(REFRESH_PARALLEL)
    n = len(routes)

    async def one(route):
        async with sem:
            if job["error"]:
                return
            try:
                await pipeline.analyze_library_route(route)
            except WeatherLimitError as e:
                _update(job, error=e.user_message())
                return
            except Exception as e:
                logger.warning("refresh %s: %r", route["name"], e)
                job["failed"].append(route["name"])
            done = job["routes_done"] + 1
            _update(job, routes_done=done, progress=round(done / n, 3), stage=f"Посчитано {done} из {n}: {route['name']}")

    await asyncio.gather(*(one(r) for r in routes))


# ── helpers ──────────────────────────────────────────────────────────

def _user_error(e: Exception) -> str:
    if isinstance(e, WeatherLimitError):
        return e.user_message()
    return "Ошибка при расчёте, попробуй ещё раз"


def temp_gpx_path() -> str:
    os.makedirs(TMP_DIR, exist_ok=True)
    fd, path = tempfile.mkstemp(suffix=".gpx", dir=TMP_DIR)
    os.close(fd)
    return path


def stash_upload(src_fileobj) -> str:
    """Save an uploaded file to a temporary GPX (the job deletes it itself)."""
    os.makedirs(TMP_DIR, exist_ok=True)
    fd, path = tempfile.mkstemp(suffix=".gpx", dir=TMP_DIR)
    with os.fdopen(fd, "wb") as out:
        shutil.copyfileobj(src_fileobj, out)
    return path
