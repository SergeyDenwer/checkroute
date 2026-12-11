"""
On-disk store of route analysis results (cache/analyses/<id>.json).

Written by background jobs (jobs.py), read by the API — the app and the Mini App. The JSON
is self-contained: track, points and per-day state, no model re-run needed.
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime
from typing import Callable, List, Optional, Set

from route_result import RouteMapData, bad_stretches, nearest_point_index, stretch_trend

logger = logging.getLogger(__name__)

# Bumped when an analysis gains data a refresh should add to older ones
# (2: OSM road type and DEM aspect / slope / TPI per point, for the road wetness)
PAYLOAD_VERSION = 2
STORE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache", "analyses")
MAX_STORED = int(os.getenv("MAX_STORED_ANALYSES", "200"))
TRACK_MIN_STEP_KM = 0.015   # track thinning: points no closer than ~15 m

VERDICT_LABELS = {0: "ДОЖДЬ", 1: "НЕЛЬЗЯ", 2: "СКОРЕЕ НЕЛЬЗЯ", 3: "СКОРЕЕ МОЖНО", 4: "МОЖНО"}


def _thin_track(track, cum):
    """Keep points no closer than TRACK_MIN_STEP_KM apart (always keep the first and last)."""
    keep = [0]
    for i in range(1, len(track) - 1):
        if cum[i] - cum[keep[-1]] >= TRACK_MIN_STEP_KM:
            keep.append(i)
    if len(track) > 1:
        keep.append(len(track) - 1)
    return keep


def _stretch_json(st, trend=None) -> dict:
    parts = sorted([st] + st.repeats, key=lambda p: p.start_km)
    return {
        "moisture_pct": trend.moisture_pct if trend else None,
        "dry_by": trend.dry_by if trend else None,
        "start_km": round(st.start_km, 2),
        "end_km": round(st.end_km, 2),
        "length_km": round(st.length_km, 2),
        "worst": st.worst,
        "spans": [[round(p.start_km, 2), round(p.end_km, 2)] for p in parts],
    }


def build_payload(route_name: str, card_data) -> dict:
    """JSON representation of an analysis from RouteCardData (with map_data filled in)."""
    md: RouteMapData = card_data.map_data
    cum, idx = nearest_point_index(md.track, md.points)
    keep = _thin_track(md.track, cum)
    track = [[round(md.track[i][0], 6), round(md.track[i][1], 6), idx[i]] for i in keep]

    # Each checkpoint's coordinate is the track point nearest by distance
    point_coords = []
    k = 0
    for d, _ in md.points:
        while k + 1 < len(cum) and abs(cum[k + 1] - d) <= abs(cum[k] - d):
            k += 1
        point_coords.append(md.track[k])

    points = []
    for n, ((d, _), (lat, lon)) in enumerate(zip(md.points, point_coords)):
        info = md.info[n] if n < len(md.info) else {}
        points.append({"km": round(d, 2), "lat": round(lat, 6), "lon": round(lon, 6), **info})

    days = []
    for n, day in enumerate(md.days):
        stretches = bad_stretches(md.for_day(day))
        days.append({
            "date": day.date,
            "label": day.label,
            "level": day.level,
            "verdict": VERDICT_LABELS.get(day.level, ""),
            "rain_mm": round(day.rain_mm, 1),
            "statuses": day.statuses,
            "moisture": day.moisture,
            "phases": day.phases,
            "our_rel": day.our_rel,
            "om_rel": day.om_rel,
            "stretches": [_stretch_json(st, stretch_trend(md, n, st)) for st in stretches],
        })

    return {
        "route_name": route_name,
        "version": PAYLOAD_VERSION,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "second_opinion": md.second_opinion,
        "rain_now": md.rain_now,
        "snow_now": md.snow_now,
        "length_km": card_data.length_km,
        "step_km": md.step_km,
        "condition_index": card_data.condition_index,
        "pct": [round(card_data.dry_pct), round(card_data.wet_pct),
                round(card_data.mud_pct), round(card_data.swamp_pct)],
        "track": track,
        "points": points,
        "days": days,
    }


# Below this share of unpaved distance a route counts as paved ("asphalt" tab in the app)
GROUND_MIN_SHARE = 0.05


def ground_share(payload: dict) -> Optional[float]:
    """Share of the route distance that is not paved (first day's statuses)."""
    pts = payload.get("points") or []
    st = (payload.get("days") or [{}])[0].get("statuses") or []
    total = ground = 0.0
    for i, p in enumerate(pts):
        step = (pts[i + 1]["km"] if i + 1 < len(pts) else p["km"]) - p["km"]
        total += step
        if i < len(st) and st[i] != "paved":
            ground += step
    return round(ground / total, 3) if total else None


def route_kind(payload: dict) -> str:
    """"gravel" — has unpaved stretches worth a mud forecast, "paved" — (almost) all asphalt."""
    share = ground_share(payload)
    return "paved" if share is not None and share < GROUND_MIN_SHARE else "gravel"


def save(payload: dict) -> str:
    aid = uuid.uuid4().hex[:12]
    payload = {"id": aid, **payload}
    os.makedirs(STORE_DIR, exist_ok=True)
    path = os.path.join(STORE_DIR, f"{aid}.json")
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(path + ".tmp", path)
    _prune()
    return aid


def _valid_id(aid: str) -> bool:
    return 0 < len(aid) <= 32 and all(c in "0123456789abcdef" for c in aid)


def load(aid: str) -> Optional[dict]:
    if not _valid_id(aid):
        return None
    try:
        with open(os.path.join(STORE_DIR, f"{aid}.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _files_newest_first() -> List[str]:
    try:
        names = [n for n in os.listdir(STORE_DIR) if n.endswith(".json")]
    except OSError:
        return []
    paths = [os.path.join(STORE_DIR, n) for n in names]
    return sorted(paths, key=os.path.getmtime, reverse=True)


# ids that pruning must keep (the latest analyses of active routes); set by route_library
protected_ids: Callable[[], Set[str]] = lambda: set()


def _prune() -> None:
    keep = protected_ids()
    for path in _files_newest_first()[MAX_STORED:]:
        if os.path.basename(path)[:-5] in keep:
            continue
        try:
            os.remove(path)
        except OSError:
            pass


def delete(aid: str) -> None:
    if _valid_id(aid or ""):
        try:
            os.remove(os.path.join(STORE_DIR, f"{aid}.json"))
        except OSError:
            pass


def list_recent(limit: int = 30) -> List[dict]:
    """Brief summary of recent analyses for the list in the Mini App."""
    out = []
    for path in _files_newest_first()[:limit]:
        try:
            with open(path, encoding="utf-8") as fh:
                p = json.load(fh)
        except (OSError, ValueError):
            continue
        out.append({
            "id": p["id"],
            "route_name": p["route_name"],
            "created_at": p["created_at"],
            "length_km": p["length_km"],
            "days": [{"label": d["label"], "level": d["level"]} for d in p["days"]],
        })
    return out
