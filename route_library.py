""""My routes" — the list of GPX tracks for the /batch summary.

Stored in DATA_DIR (default: data/ next to the code — not a cache, do not delete):
  data/library.json         — [{id, name, gpx, komoot, added_at, last_aid, analyzed_at}, ...]
  data/routes/<id>.gpx      — the tracks themselves

Written by the API and background jobs (threads), so every change happens under a file
lock: read → modify → write atomically.

On first run the list is populated from the repository's routes/ folder
(+ Komoot links from routes/routes.json).
"""

import fcntl
import json
import logging
import os
import re
import secrets
import shutil
from contextlib import contextmanager
from datetime import datetime
from typing import List, Optional

logger = logging.getLogger(__name__)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.getenv("DATA_DIR", os.path.join(APP_DIR, "data"))
LIB_PATH = os.path.join(DATA_DIR, "library.json")
GPX_DIR = os.path.join(DATA_DIR, "routes")
SEED_DIR = os.path.join(APP_DIR, "routes")
# Copies of uploaded GPX files by analysis id, so "add to my routes" works after an analysis
UPLOADS_DIR = os.path.join(APP_DIR, "cache", "uploads")
MAX_UPLOADS = 200

_ID_RE = re.compile(r"^[0-9a-f]{12}$")


@contextmanager
def _locked():
    os.makedirs(GPX_DIR, exist_ok=True)
    with open(os.path.join(DATA_DIR, ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _read() -> Optional[list]:
    try:
        with open(LIB_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def _write(items: list) -> None:
    tmp = LIB_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=1)
    os.replace(tmp, LIB_PATH)


def _seed() -> list:
    """First run: routes from the repository's routes/ folder."""
    items = []
    if not os.path.isdir(SEED_DIR):
        return items
    komoot = {}
    try:
        with open(os.path.join(SEED_DIR, "routes.json"), encoding="utf-8") as f:
            komoot = json.load(f)
    except Exception:
        pass
    for fn in sorted(os.listdir(SEED_DIR)):
        if not fn.lower().endswith(".gpx"):
            continue
        rid = secrets.token_hex(6)
        shutil.copyfile(os.path.join(SEED_DIR, fn), os.path.join(GPX_DIR, f"{rid}.gpx"))
        items.append({
            "id": rid,
            "name": os.path.splitext(fn)[0].replace("_", " "),
            "komoot": komoot.get(fn, ""),
            "added_at": datetime.now().isoformat(timespec="seconds"),
            "last_aid": None,
            "analyzed_at": None,
        })
    logger.info("route_library: populated from routes/ — %d routes", len(items))
    return items


def _load_or_seed() -> list:
    items = _read()
    if items is None:
        items = _seed()
        _write(items)
    return items


def list_routes() -> List[dict]:
    with _locked():
        return _load_or_seed()


def get(rid: str) -> Optional[dict]:
    if not _ID_RE.match(rid or ""):
        return None
    return next((r for r in list_routes() if r["id"] == rid), None)


def gpx_path(rid: str) -> str:
    if not _ID_RE.match(rid or ""):
        raise ValueError("bad route id")
    return os.path.join(GPX_DIR, f"{rid}.gpx")


def add(name: str, src_gpx: str, komoot: str = "") -> dict:
    """Add a route (a copy of the GPX). If a route with the same name already exists,
    update its track instead of creating a duplicate. Returns the entry."""
    with _locked():
        items = _load_or_seed()
        same = next((r for r in items if komoot and r.get("komoot") == komoot), None) or \
            next((r for r in items if r["name"].casefold() == name.casefold()), None)
        if same is not None:
            shutil.copyfile(src_gpx, os.path.join(GPX_DIR, f"{same['id']}.gpx"))
            if komoot:
                same["komoot"] = komoot
            _write(items)
            return same
        rid = secrets.token_hex(6)
        shutil.copyfile(src_gpx, os.path.join(GPX_DIR, f"{rid}.gpx"))
        item = {"id": rid, "name": name, "komoot": komoot,
                "added_at": datetime.now().isoformat(timespec="seconds"),
                "last_aid": None, "analyzed_at": None}
        items.append(item)
        _write(items)
        return item


def rename(rid: str, name: str) -> Optional[dict]:
    with _locked():
        items = _load_or_seed()
        for r in items:
            if r["id"] == rid:
                r["name"] = name
                _write(items)
                return r
    return None


def remove(rid: str) -> bool:
    with _locked():
        items = _load_or_seed()
        keep = [r for r in items if r["id"] != rid]
        if len(keep) == len(items):
            return False
        _write(keep)
    try:
        os.unlink(gpx_path(rid))
    except OSError:
        pass
    return True


def set_analysis(rid: str, aid: str) -> None:
    """Record the route's latest analysis (for the summary and the Mini App)."""
    with _locked():
        items = _load_or_seed()
        for r in items:
            if r["id"] == rid:
                r["last_aid"] = aid
                r["analyzed_at"] = datetime.now().isoformat(timespec="seconds")
        _write(items)


def find_by_aid(aid: str) -> Optional[dict]:
    return next((r for r in list_routes() if r.get("last_aid") == aid), None)


# ── Copies of uploaded GPX ─────────────────────────────────────────────────────

def keep_upload(aid: str, src_gpx: str) -> None:
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    shutil.copyfile(src_gpx, os.path.join(UPLOADS_DIR, f"{aid}.gpx"))
    files = sorted((os.path.join(UPLOADS_DIR, f) for f in os.listdir(UPLOADS_DIR)),
                   key=os.path.getmtime)
    for old in files[:-MAX_UPLOADS]:
        try:
            os.unlink(old)
        except OSError:
            pass


def upload_path(aid: str) -> Optional[str]:
    if not _ID_RE.match(aid or ""):
        return None
    p = os.path.join(UPLOADS_DIR, f"{aid}.gpx")
    return p if os.path.isfile(p) else None
