"""Weather along the ride: for each checkpoint, the hourly forecast at the time the rider
gets there (start time + distance / average speed + the stops passed on the way).

Temperature and wind are interpolated between hours; precipitation is the hourly sum of
the hour the point falls into. Wind is split into components relative to the direction
of travel: head (positive — headwind, negative — tailwind) and side (positive — from the
right, negative — from the left).

Weather comes from the per-cell files saved by the route's latest analysis
(weather.recent_for_cells), whatever their age: nothing here goes to Open-Meteo, except
for cells that were never fetched.
"""

import logging
import math
from datetime import datetime, timedelta

import road_wetness as RW
import weather as W

logger = logging.getLogger(__name__)

DEFAULT_SPEED_KMH = 18.0
DEFAULT_START = "09:00"
MAX_STOPS = 10
MAX_STOP_MIN = 720

# Precipitation that counts as "rain on the way", mm/h (the same as raining on the road)
RAIN_MMH = RW.RAINING_MMH


def _bearing(lat1, lon1, lat2, lon2) -> float:
    """Initial bearing from point 1 to point 2, degrees clockwise from north."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(x, y)) % 360


def _travel_bearings(points: list) -> list:
    """Direction of travel at each point: from the previous to the next point (±1 km)."""
    n = len(points)
    out = []
    for i in range(n):
        a = i
        while a > 0 and points[i]["km"] - points[a]["km"] < 0.5:
            a -= 1
        b = i
        while b < n - 1 and points[b]["km"] - points[i]["km"] < 0.5:
            b += 1
        if a == b:
            out.append(None)
        else:
            out.append(_bearing(points[a]["lat"], points[a]["lon"], points[b]["lat"], points[b]["lon"]))
    return out


def _hourly_at(hourly: dict, index: dict, t: datetime):
    """Hourly values at local time t: temperature/wind interpolated, precipitation of the
    hour that contains t (Open-Meteo hourly sums are for the preceding hour)."""
    h0 = t.replace(minute=0, second=0, microsecond=0)
    i0 = index.get(h0.strftime("%Y-%m-%dT%H:00"))
    if i0 is None or i0 + 1 >= len(hourly["time"]):
        return None
    f = (t - h0).total_seconds() / 3600
    i1 = i0 + 1

    def lerp(key):
        if key not in hourly:
            return None
        v0, v1 = hourly[key][i0], hourly[key][i1]
        if v0 is None or v1 is None:
            return v0 if v1 is None else v1
        return v0 + (v1 - v0) * f

    # wind direction: interpolate the vector (the direction the wind blows FROM)
    def vec(i):
        s, d = hourly["wind_speed_10m"][i], hourly["wind_direction_10m"][i]
        if s is None or d is None:
            return 0.0, 0.0
        r = math.radians(d)
        return s * math.sin(r), s * math.cos(r)
    (x0, y0), (x1, y1) = vec(i0), vec(i1)
    wx, wy = x0 + (x1 - x0) * f, y0 + (y1 - y0) * f
    ip = i1      # hour bucket after t: at 09:00 sharp the rider is in 09–10, not 08–09
    pop = hourly.get("precipitation_probability", [None] * len(hourly["time"]))[ip]
    # the main model's precipitation weighted by the ensemble probability: a week ahead one
    # model often rains where 3–5 % of the ensemble does (see RW.rain_confidence)
    conf = RW.rain_confidence(pop)
    raw = hourly["precipitation"][ip]
    return {
        "temp": lerp("temperature_2m"),
        "feels": lerp("apparent_temperature"),   # "feels like": wind, humidity, sun
        "wind": lerp("wind_speed_10m"),
        "gust": lerp("wind_gusts_10m"),
        "wind_from": math.degrees(math.atan2(wx, wy)) % 360 if (wx or wy) else None,
        "precip": None if raw is None else raw * conf,
        "snow": None if hourly["snowfall"][ip] is None else hourly["snowfall"][ip] * conf,
        "cloud": lerp("cloud_cover"),                     # %
        "pop": pop,                                       # %
    }


def _weighted_median(pairs):
    """Value that holds on at least half of the distance: [(value, km)] → value."""
    pairs = sorted(pairs)
    total = sum(w for _, w in pairs)
    if not pairs or not total:
        return pairs[len(pairs) // 2][0] if pairs else None
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= total / 2:
            return v
    return pairs[-1][0]


def _weather(payload: dict):
    """Weather cells of the route's checkpoints: (cell index per point, Open-Meteo responses,
    road wetness cache shared across dates)."""
    cells, index = W.group_by_cell([(p["lat"], p["lon"]) for p in payload["points"]],
                                   elevations=[p.get("ele") for p in payload["points"]])
    return index, W.recent_for_cells(cells, max_age_s=None), {}


def normalize_stops(stops, length_km: float) -> list:
    """Stops as [{"km", "min"}], sorted by km: inside the route, 1…MAX_STOP_MIN minutes,
    at most MAX_STOPS. Raises ValueError on anything else."""
    out = []
    for s in stops or []:
        km, mins = float(s["km"]), int(round(float(s["min"])))
        if not 0 <= km <= length_km or not 1 <= mins <= MAX_STOP_MIN:
            raise ValueError(s)
        out.append({"km": round(km, 1), "min": mins})
    if len(out) > MAX_STOPS:
        raise ValueError("too many stops")
    return sorted(out, key=lambda s: s["km"])


def _stops_before(stops: list, km: float) -> float:
    """Minutes spent at stops before reaching km (a point right at a stop is reached before it)."""
    return sum(s["min"] for s in stops if s["km"] < km)


def ride_forecast(payload: dict, date: str, start: str, speed_kmh: float, weather=None,
                  stops=None) -> dict:
    """Weather at each checkpoint at arrival time. date "YYYY-MM-DD", start "HH:MM"
    (local time of the route), speed — average km/h, stops — normalize_stops(). weather —
    _weather(payload), to reuse across several dates."""
    points = payload["points"]
    stops = stops or []
    t0 = datetime.fromisoformat(f"{date}T{start}")

    def at(km):
        return t0 + timedelta(hours=km / speed_kmh, minutes=_stops_before(stops, km))

    if weather:
        index, recent, road_cache = weather
    else:
        (index, recent, _), road_cache = _weather(payload), None
    idx_maps = [{t: k for k, t in enumerate(r["hourly"]["time"])} for r in recent]
    bearings = _travel_bearings(points)

    out = []
    arrivals = []
    for p, ci, brg in zip(points, index, bearings):
        t = at(p["km"])
        arrivals.append(t)
        w = _hourly_at(recent[ci]["hourly"], idx_maps[ci], t)
        row = {"km": p["km"], "t": t.strftime("%H:%M")}
        if w is None:
            row["beyond"] = True          # outside the forecast range
            out.append(row)
            continue
        head = side = None
        if w["wind"] is not None and w["wind_from"] is not None and brg is not None:
            head = w["wind"] * math.cos(math.radians(w["wind_from"] - brg))
            side = w["wind"] * math.sin(math.radians(w["wind_from"] - brg))
        row.update({
            "temp": _r(w["temp"], 1), "feels": _r(w["feels"], 1), "precip": _r(w["precip"], 2), "snow": _r(w["snow"], 2),
            "wind": _r(w["wind"], 1), "gust": _r(w["gust"], 1),
            "wind_from": _r(w["wind_from"], 0), "head": _r(head, 1), "side": _r(side, 1),
            "brg": _r(brg, 0),
            "cloud": _r(w["cloud"], 0), "pop": w["pop"],
        })
        out.append(row)
    # water on the asphalt at arrival (paved points only)
    try:
        road = RW.road_along(points, index, recent, arrivals, road_cache)
    except Exception:
        logger.exception("road wetness failed")
        road = [None] * len(points)
    for row, rd in zip(out, road):
        if rd is not None and not row.get("beyond"):
            row["road"] = rd["cls"]
            row["road_w"] = rd["w"]
            if "dry_at" in rd:
                row["road_dry_t"] = rd["dry_at"].strftime("%H:%M")
                row["_dry_at"] = rd["dry_at"]
    summary = _summary(out, speed_kmh)
    for row in out:
        row.pop("_dry_at", None)          # internal: only for the summary
    finish = t0 + timedelta(hours=payload["length_km"] / speed_kmh,
                            minutes=sum(s["min"] for s in stops))
    return {"date": date, "start": start, "speed": speed_kmh,
            "finish": finish.strftime("%H:%M"),
            "finish_next_day": finish.date() > t0.date(),
            "stops": [{**s, "t": at(s["km"]).strftime("%H:%M"),
                       "t_out": (at(s["km"]) + timedelta(minutes=s["min"])).strftime("%H:%M")} for s in stops],
            "points": out, "summary": summary}


def _r(v, nd):
    return None if v is None else round(v, nd) if nd else round(v)


def _summary(rows: list, speed: float) -> dict:
    known = [r for r in rows if not r.get("beyond")]
    if not known:
        return {"beyond": True}
    temps = [r["temp"] for r in known if r.get("temp") is not None]
    feels = [r["feels"] for r in known if r.get("feels") is not None]
    # each point stands for the distance to the next one
    steps = [(rows[i + 1]["km"] - rows[i]["km"]) if i + 1 < len(rows) else 0 for i in range(len(rows))]

    wet = [r for r in known if (r.get("precip") or 0) >= RAIN_MMH]
    rain_mm = sum((r.get("precip") or 0) * s / speed for r, s in zip(rows, steps) if not r.get("beyond"))
    gusts = [r["gust"] for r in known if r.get("gust") is not None]
    clouds = [r["cloud"] for r in known if r.get("cloud") is not None]
    pops = [r["pop"] for r in known if r.get("pop") is not None]
    return {
        "temp_min": min(temps) if temps else None,
        "temp_max": max(temps) if temps else None,
        "feels_min": min(feels) if feels else None,
        "feels_max": max(feels) if feels else None,
        "rain_from_km": wet[0]["km"] if wet else None,
        "rain_from_t": wet[0]["t"] if wet else None,
        "rain_km": round(sum(s for r, s in zip(rows, steps) if (r.get("precip") or 0) >= RAIN_MMH), 1),
        "rain_mm": round(rain_mm, 1),          # roughly what falls on the rider
        "snow": any((r.get("snow") or 0) > 0 for r in known),
        "gust_max": max(gusts) if gusts else None,
        "cloud_mean": round(sum(clouds) / len(clouds)) if clouds else None,
        "pop_max": max(pops) if pops else None,
        "pop_typ": _weighted_median([(r["pop"], st) for r, st in zip(rows, steps)
                                     if not r.get("beyond") and r.get("pop") is not None]),
        "partial": len(known) < len(rows),      # part of the ride is beyond the forecast
        **_road_summary(rows, steps),
    }


def _road_summary(rows: list, steps: list) -> dict:
    """Share of the paved distance by road state, and when the wet asphalt dries."""
    paved = [(r, s) for r, s in zip(rows, steps) if r.get("road")]
    total = sum(s for _, s in paved)
    if not total:
        return {}

    def pct(classes):
        return round(100 * sum(s for r, s in paved if r["road"] in classes) / total)

    dry_ts = [r["_dry_at"] for r, _ in paved if r.get("_dry_at")]
    return {
        "road_paved_km": round(total, 1),
        "road_wet_pct": pct(RW.WET_CLASSES),
        "road_damp_pct": pct({"damp", "melt"}),
        "road_melt_pct": pct({"melt"}),
        "road_ice_pct": pct({"ice"}),
        "road_snow_pct": pct({"snow"}),
        # all of the wet part is dry by then (datetimes: an evening ride may dry after midnight)
        "road_dry_t": max(dry_ts).strftime("%H:%M") if dry_ts else None,
    }


# Day squares of road routes: share of the ride on wet asphalt or in the rain
ROAD_DAY_LEVELS = (5, 25, 60)   # % of the distance: < 5 dry, < 25 wet in places, < 60 wet, else very wet


def road_days(payload: dict, start: str, speed_kmh: float, stops=None) -> list:
    """Per forecast day of the analysis: {"date", "level" 0–3 or None beyond the forecast,
    "wet_pct", "ice", "wind", "head", "gust", "temp", "feels"} for a ride at start / speed.
    Gravel routes use only the wind and temperature (their squares show the mud)."""
    weather = _weather(payload)
    out = []
    for d in payload["days"]:
        res = ride_forecast(payload, d["date"], start, speed_kmh, weather, stops)
        rows = res["points"]
        steps = [(rows[i + 1]["km"] - rows[i]["km"]) if i + 1 < len(rows) else 0 for i in range(len(rows))]
        known = [(r, s) for r, s in zip(rows, steps) if not r.get("beyond")]
        total = sum(s for _, s in known)
        if not total:
            out.append({"date": d["date"], "level": None})
            continue
        wet = sum(s for r, s in known
                  if r.get("road") in RW.WET_CLASSES
                  or (r.get("precip") or 0) >= RAIN_MMH)
        pct = round(100 * wet / total)
        level = sum(pct >= t for t in ROAD_DAY_LEVELS)
        out.append({"date": d["date"], "level": level, "wet_pct": pct,
                    "ice": any(r.get("road") == "ice" for r, _ in known),
                    **_wind_day(known), **_temp_day(known)})
    return out


def _temp_day(known: list) -> dict:
    """Temperature over the ride, weighted by distance: mean air and "feels like", min / max air, °C."""
    out = {}
    for key, src in (("temp", "temp"), ("feels", "feels")):
        w = [(r[src], s) for r, s in known if r.get(src) is not None]
        total = sum(s for _, s in w)
        if total:
            out[key] = round(sum(v * s for v, s in w) / total, 1)
    temps = [r["temp"] for r, _ in known if r.get("temp") is not None]
    if temps:
        out["temp_min"], out["temp_max"] = min(temps), max(temps)
    return out


def _wind_day(known: list) -> dict:
    """Wind over the ride, weighted by distance: mean speed, mean along-track component
    (positive — headwind) and the strongest gust, m/s."""
    w = [(r, s) for r, s in known if r.get("wind") is not None]
    total = sum(s for _, s in w)
    if not total:
        return {}
    gusts = [r["gust"] for r, _ in w if r.get("gust") is not None]
    return {"wind": round(sum(r["wind"] * s for r, s in w) / total, 1),
            "head": round(sum((r.get("head") or 0) * s for r, s in w) / total, 1) + 0.0,   # no -0.0
            "gust": max(gusts) if gusts else None}
