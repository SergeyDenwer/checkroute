"""Ride settings of a saved route (start, speed, stops) and its road day squares.

The squares of a paved route are computed from the route's latest analysis and the weather
saved with it, and stored in the library: when the route is analysed and when its ride
settings change. Nothing is computed or fetched while the list is read.
"""

import logging
import threading

import analysis_store
import komoot
import ride_weather
import route_library

logger = logging.getLogger(__name__)

# One computation at a time: ~60 MB at peak for a long route, on a 1 GB server
_road_lock = threading.Lock()


def komoot_speed(route: dict, fetch: bool = True):
    """Planned Komoot speed of a saved route, fetched once and cached in the library.
    fetch=False — only the cached value."""
    if not route.get("komoot"):
        return None
    if "komoot_speed" not in route and fetch:
        route = route_library.update(route["id"], komoot_speed=komoot.fetch_speed(route["komoot"])) or route
    return route.get("komoot_speed")


def planned_speed(route, fetch: bool = True):
    """(speed, "komoot" / "strava") planned by the route's source, or (None, None)."""
    if not route:
        return None, None
    if route.get("komoot"):
        return komoot_speed(route, fetch), "komoot"
    if route.get("strava_speed"):
        return route["strava_speed"], "strava"
    return None, None


def ride_settings(route, fetch: bool = True):
    """Start, speed, speed source and the planned speed of a saved route (or the defaults):
    saved settings → Komoot's / Strava's planned speed → 09:00 / 18 km/h. The planned speed
    is (speed, source)."""
    plan = planned_speed(route, fetch)
    start = (route or {}).get("ride_start") or ride_weather.DEFAULT_START
    if (route or {}).get("ride_speed"):
        return start, route["ride_speed"], "user", plan
    if plan[0]:
        return start, plan[0], plan[1], plan
    return start, ride_weather.DEFAULT_SPEED_KMH, "default", plan


def update_road_days(rid: str) -> None:
    """Recompute and store the road day squares of a route (None for gravel / archived /
    not analysed routes). On failure the previous squares stay."""
    route = route_library.get(rid)
    if route is None:
        return
    payload = analysis_store.load(route["last_aid"]) if route.get("last_aid") else None
    if payload is None or route.get("archived") or route_library.kind_of(route) != "paved":
        route_library.update(rid, road_days=None)
        return
    try:
        start, speed, _, _ = ride_settings(route)
        stops = ride_weather.normalize_stops(route.get("ride_stops"), payload["length_km"])
        with _road_lock:
            days = ride_weather.road_days(payload, start, float(speed), stops)
    except Exception as e:
        logger.warning("road days %s: %r", route.get("name"), e)
        return
    route_library.update(rid, road_days=days)
