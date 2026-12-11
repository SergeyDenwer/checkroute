"""Saved routes ("Мои маршруты"): GPX tracks the user added from the app.

Stored in DATA_DIR (default: data/ next to the code — not a cache, do not delete):
  data/library.json         — [{id, name, komoot, added_at, last_aid, analyzed_at,
                                archived, archived_at, kind, ride_start, ride_speed,
                                komoot_speed}, ...]
  data/routes/<id>.gpx      — the tracks themselves

Routes are of two kinds (from the latest analysis): "gravel" and "paved" (under 5%
unpaved, only the weather along the ride matters). Active routes are recomputed by the
batch refresh; there are at most MAX_ACTIVE of them of each kind. Archived routes (one
archive for both kinds) are only computed on request.
A route added while the active list of its kind is full goes straight to the archive.
Archived routes keep no analysis: it is deleted on archiving (and recomputed on return or
when opened), so old payloads never pile up or get out of date.

Written by the API and background jobs (threads), so every change happens under a file
lock: read → modify → write atomically.
"""

import fcntl
import json
import logging
import os
import re
import secrets
import shutil

import analysis_store
from contextlib import contextmanager
from datetime import datetime
from typing import List, Optional

logger = logging.getLogger(__name__)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.getenv("DATA_DIR", os.path.join(APP_DIR, "data"))
LIB_PATH = os.path.join(DATA_DIR, "library.json")
GPX_DIR = os.path.join(DATA_DIR, "routes")
MAX_ACTIVE = int(os.getenv("MAX_ACTIVE_ROUTES", "10"))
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


KINDS = ("gravel", "paved")


class ActiveLimitError(Exception):
    """The active list of this kind is full (MAX_ACTIVE)."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def _load() -> list:
    return _read() or []


def kind_of(r: dict) -> str:
    return r.get("kind") or "gravel"


def active_count(items: list, kind: Optional[str] = None) -> int:
    return sum(1 for r in items if not r.get("archived") and (kind is None or kind_of(r) == kind))


def list_routes() -> List[dict]:
    with _locked():
        return _load()


def get(rid: str) -> Optional[dict]:
    if not _ID_RE.match(rid or ""):
        return None
    return next((r for r in list_routes() if r["id"] == rid), None)


def gpx_path(rid: str) -> str:
    if not _ID_RE.match(rid or ""):
        raise ValueError("bad route id")
    return os.path.join(GPX_DIR, f"{rid}.gpx")


def add(name: str, src_gpx: str, komoot: str = "", kind: str = "gravel") -> dict:
    """Add a route (a copy of the GPX). If the same Komoot tour is already saved, update its
    track instead of creating a duplicate (names are not unique: two tours may share one).
    A new route goes to the archive when the active list of its kind is full. Returns the entry."""
    with _locked():
        items = _load()
        same = next((r for r in items if komoot and r.get("komoot") == komoot), None)
        if same is not None:
            shutil.copyfile(src_gpx, os.path.join(GPX_DIR, f"{same['id']}.gpx"))
            same.pop("komoot_speed", None)     # the tour may have changed
            _write(items)
            return same
        rid = secrets.token_hex(6)
        shutil.copyfile(src_gpx, os.path.join(GPX_DIR, f"{rid}.gpx"))
        now = datetime.now().isoformat(timespec="seconds")
        full = active_count(items, kind) >= MAX_ACTIVE
        item = {"id": rid, "name": name, "komoot": komoot, "added_at": now, "kind": kind,
                "last_aid": None, "analyzed_at": None,
                "archived": full, "archived_at": now if full else None}
        items.append(item)
        _write(items)
        return item


def rename(rid: str, name: str) -> Optional[dict]:
    with _locked():
        items = _load()
        for r in items:
            if r["id"] == rid:
                r["name"] = name
                _write(items)
                return r
    return None


def set_archived(rid: str, archived: bool) -> Optional[dict]:
    """Move a route to / from the archive. Raises ActiveLimitError when un-archiving
    into a full active list. Returns the entry or None if not found."""
    with _locked():
        items = _load()
        r = next((x for x in items if x["id"] == rid), None)
        if r is None:
            return None
        if bool(r.get("archived")) == archived:
            return r
        if not archived and active_count(items, kind_of(r)) >= MAX_ACTIVE:
            raise ActiveLimitError(kind_of(r))
        r["archived"] = archived
        r["archived_at"] = datetime.now().isoformat(timespec="seconds") if archived else None
        old_aid = r.get("last_aid") if archived else None
        if archived:
            r["last_aid"] = r["analyzed_at"] = None
        _write(items)
    if old_aid:
        analysis_store.delete(old_aid)
    return r


def update(rid: str, **fields) -> Optional[dict]:
    """Set arbitrary fields of a route (ride settings, cached Komoot speed)."""
    with _locked():
        items = _load()
        for r in items:
            if r["id"] == rid:
                r.update(fields)
                _write(items)
                return r
    return None


def remove(rid: str) -> bool:
    with _locked():
        items = _load()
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
    """Record the route's latest analysis; the kind (gravel / paved) follows from it. An
    active route whose kind changes into a full list goes to the archive (keeping this
    analysis: it was just computed and is about to be looked at)."""
    payload = analysis_store.load(aid)
    with _locked():
        items = _load()
        for r in items:
            if r["id"] == rid:
                r["last_aid"] = aid
                r["analyzed_at"] = datetime.now().isoformat(timespec="seconds")
                kind = analysis_store.route_kind(payload) if payload else kind_of(r)
                if (kind != kind_of(r) and not r.get("archived")
                        and active_count(items, kind) >= MAX_ACTIVE):
                    r["archived"] = True
                    r["archived_at"] = r["analyzed_at"]
                r["kind"] = kind
        _write(items)


def _active_aids() -> set:
    """Latest analyses of active routes — never pruned. Read without the lock (the file is
    replaced atomically, and pruning may run while a caller holds the lock)."""
    try:
        return {r["last_aid"] for r in (_read() or []) if r.get("last_aid") and not r.get("archived")}
    except (OSError, ValueError):
        return set()


analysis_store.protected_ids = _active_aids


def backfill_kinds() -> int:
    """Set the kind of routes saved before kinds existed (from their latest analysis)."""
    with _locked():
        items = _load()
        n = 0
        for r in items:
            if "kind" not in r and r.get("last_aid"):
                payload = analysis_store.load(r["last_aid"])
                if payload:
                    r["kind"] = analysis_store.route_kind(payload)
                    n += 1
        if n:
            _write(items)
    return n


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
