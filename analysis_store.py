"""
On-disk store of route analysis results (cache/analyses/<id>.json).

Written by background jobs (jobs.py), read by the API for the app. The JSON
is self-contained: track, points and per-day state, no model re-run needed.
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Callable, List, Optional, Set

from route_result import RouteMapData, bad_stretches, nearest_point_index, stretch_trend

logger = logging.getLogger(__name__)

# Bumped when an analysis gains data a refresh should add to older ones
# (2: OSM road type and DEM aspect / slope / TPI per point, for the road wetness)
PAYLOAD_VERSION = 2
STORE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache", "analyses")
MAX_STORED = int(os.getenv("MAX_STORED_ANALYSES", "200"))
TRACK_MIN_STEP_KM = 0.015   # track thinning: points no closer than ~15 m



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
        "utc_offset_s": md.utc_offset_s,
        "length_km": card_data.length_km,
        "step_km": md.step_km,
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


# Age of a route's data (its latest analysis — and the weather fetched with it), hours:
# up to the first bound "fresh", up to the second "aging" (show the age), then "stale".
# Road wetness depends on the hour of the rain, so it ages faster than the mud.
AGE_HOURS = {"paved": (3, 12), "gravel": (6, 24)}


def age_level(computed_at: Optional[str], kind: str) -> str:
    """"fresh" / "aging" / "stale" for an analysis made at computed_at (ISO, server time)."""
    if not computed_at:
        return "stale"
    hours = (datetime.now() - datetime.fromisoformat(computed_at).replace(tzinfo=None)).total_seconds() / 3600
    fresh, aging = AGE_HOURS.get(kind, AGE_HOURS["gravel"])
    return "fresh" if hours < fresh else "aging" if hours < aging else "stale"


def local_today(utc_offset_s: Optional[int]) -> date:
    """Today at the route (offset from its analysis); the server's date if unknown (old analyses)."""
    if utc_offset_s is None:
        return datetime.now().date()
    return (datetime.now(timezone.utc) + timedelta(seconds=utc_offset_s)).date()


def current_days(payload: dict) -> list:
    """Days from the route's today on: after midnight there the analysis' first day is in the
    past. If all of them are (a very old analysis), the last one stays so the route still opens."""
    today = local_today(payload.get("utc_offset_s")).isoformat()
    days = payload["days"]
    left = [d for d in days if d["date"] >= today]
    return left or days[-1:]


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


GROUND_RU = (("dry", "сухо"), ("wet", "влажно"), ("mud", "грязь"), ("swamp", "месиво"))


def ground_summary(payload: dict) -> str:
    """Today's ground in words, e.g. "сухо 70% · грязь 30%" ("" for an all-asphalt route)."""
    if payload.get("rain_now"):
        return "идёт дождь"
    st = [x for x in payload["days"][0]["statuses"] if x in dict(GROUND_RU)]
    if not st:
        return ""
    parts = [(w, round(100 * st.count(k) / len(st))) for k, w in GROUND_RU]
    return " · ".join(f"{w} {v}%" for w, v in parts if v)
