#!/usr/bin/env python3
"""
Soil moisture model along a route (used by pipeline.py).

GPX → control points → surface/forest (OSM), slopes (DEM), clay (SoilGrids),
weather (Open-Meteo) → daily simulation of surface-layer moisture with
frost → point status today and forecast for the days ahead.
"""

import logging
import threading
import re
import time
import requests
from datetime import datetime, timedelta
import hashlib
import json
import math
import os

logger = logging.getLogger(__name__)
import gpxpy
from collections import OrderedDict, defaultdict


SOIL_PARAMS = {
    "capacity": 15.0,
    "desorptivity": 3.5,
    "stage1_ratio": 0.5,
    # Gravity drainage: water above field capacity (fraction of capacity) percolates
    # down; drainage_rate is the fraction of the excess per day. Without drainage, water
    # leaves the layer only by evaporation, and in winter (ETo < 1 mm/day) the ground never dries.
    "field_capacity_ratio": 0.6,
    "drainage_rate": 0.5,
}

# How many days of weather history to run before the current day (model spin-up).
# In winter evaporation is low, and rain from three weeks ago is still in the ground.
HISTORY_DAYS = 45

# Status boundaries by wetness index (wetness_index, 0…1). The index is the
# layer moisture rescaled so that the boundaries are the same for any soil:
# the real thresholds depend on texture (see apply_texture).
STATUS_THRESHOLDS = [
    (0.20, "☀️ СУХО", "dry"),
    (0.45, "🟠 ВЛАЖНО", "wet"),
    (0.75, "🔴 ГРЯЗЬ", "mud"),
    (1.00, "💀 МЕСИВО", "swamp"),
]

# ── Soil texture ──────────────────────────────────────────────────────────────
# Clay fraction (SoilGrids, 0–5 cm) sets field capacity (FC), drainage rate,
# drying rate and the "impassable" threshold.
#   Trafficability threshold: θ ≤ 0.95·FC for sands … 0.85·FC for clays
#   (Devine, Dahlke & O'Geen 2022, Soil & Tillage Research; Western Australia
#   logging rules). Clay has a higher FC, and only evaporation brings it down to the threshold —
#   drainage stops above it (Dexter & Bird 2001).
DEFAULT_CLAY_PCT = 25.0   # loam — if SoilGrids has no data for the point


def _by_clay(clay: float, sandy: float, clayey: float, lo: float = 10.0, hi: float = 45.0) -> float:
    t = min(1.0, max(0.0, (clay - lo) / (hi - lo)))
    return sandy + (clayey - sandy) * t


def apply_texture(soil_params: dict, clay_pct) -> dict:
    """Parameters that depend on clay fraction, %. None → default loam."""
    clay = clay_pct if clay_pct is not None else DEFAULT_CLAY_PCT
    return {
        **soil_params,
        "clay_pct":             clay,
        "clay_known":           clay_pct is not None,
        "field_capacity_ratio": _by_clay(clay, 0.45, 0.75),
        "drainage_rate":        _by_clay(clay, 0.80, 0.25),
        "desorptivity":         soil_params["desorptivity"] * _by_clay(clay, 1.3, 0.5),
        "mud_from_fc":          _by_clay(clay, 0.95, 0.85, 10.0, 40.0),
    }


# ── Frozen ground ─────────────────────────────────────────────────────────────
# Freeze/thaw depth from the simplified Stefan equation:
#   z = K·√(n·DD), DD — sum of freezing (thawing) degree-days, n — the
#   "air → surface" factor (snow insulates). K≈5.6 cm/√(°C·day) for moist
#   loam; Stefan overestimates, so we use 4.
# Trafficability rules follow FASST (Frankenstein & Koenig 2004, ERDC/CRREL SR-04-1):
#   frozen ≥ a few cm and not thawed on top → holds;
#   a thin layer thawed over frozen ground → the worst mud: water cannot drain down.
FROST_K_CM = 4.0
FROST_SOLID_CM = 3.0      # frozen ground supports a bike
THAW_WET_CM = 1.0         # a thawed top layer is already muddy
SNOW_INSULATES_MM = 50.0  # snow deeper than 5 cm noticeably insulates the ground


DAY_THAW_TMAX = 1.0       # above this by day, the top of the frozen layer thaws by midday


def _update_frost(frost, temp_mean: float, snow_cover_mm: float, t_max: float = None):
    """One daily step. frost = (F, T): accumulated frost and thaw, °C·day.
    Returns the new (F, T) and the phase:
      None        — no frozen ground;
      "frozen"    — frozen and does not thaw by day — holds;
      "frozen_am" — frozen, but above +1 °C by day: holds in the morning, mud by midday;
      "thaw"      — a layer thawed over frozen ground — mud, water cannot drain;
      "snow"      — snow deeper than 5 cm on the ground: status by soil moisture, with a separate flag."""
    F, T = frost
    snowy = snow_cover_mm > SNOW_INSULATES_MM
    if temp_mean < 0:
        dd = -temp_mean * (0.3 if snowy else 0.7)
        refreeze = min(T, dd)          # the thawed top refreezes first
        T -= refreeze
        F += dd - refreeze
    elif temp_mean > 0 and F > 0:
        T += temp_mean * (0.2 if snowy else 1.0)
        if T >= F:                     # thawed through the full frost depth
            F, T = 0.0, 0.0
    frost_cm = FROST_K_CM * math.sqrt(F)
    thaw_cm = FROST_K_CM * math.sqrt(T)
    phase = None
    if snowy:
        phase = "snow"
    elif F > 0:
        if thaw_cm >= THAW_WET_CM:
            phase = "thaw"
        elif frost_cm >= FROST_SOLID_CM:
            phase = "frozen"
            if t_max is not None and t_max > DAY_THAW_TMAX and not snowy:
                phase = "frozen_am"
    return (F, T), phase


def wetness_index(moisture: float, capacity: float, soil_params: dict, phase=None) -> float:
    """Moisture mapped onto the common status scale (0…1, boundaries 0.20/0.45/0.75).

    Knots as fractions of layer capacity, FC — field capacity:
      0.4·FC → 0.20 (drier — dry), mud_from_fc·FC → 0.45 (onset of mud),
      FC + 0.4·(1−FC) → 0.75 (standing water — swamp).
    Frost: "frozen" — firm (no higher than "dry"); "thaw" and "frozen_am" —
    no lower than mud unless the ground is dry (estimate for midday)."""
    r = moisture / capacity if capacity else 0.0
    if "mud_from_fc" not in soil_params:
        idx = r                                     # legacy params without texture
    else:
        fc = soil_params["field_capacity_ratio"]
        knots = [(0.0, 0.0), (0.4 * fc, 0.20), (soil_params["mud_from_fc"] * fc, 0.45),
                 (fc + 0.4 * (1 - fc), 0.75), (1.0, 1.0)]
        idx = 1.0
        for (x0, y0), (x1, y1) in zip(knots, knots[1:]):
            if r <= x1:
                idx = y0 + (y1 - y0) * (r - x0) / (x1 - x0) if x1 > x0 else y1
                break
    if phase == "frozen":
        idx = min(idx, 0.15)
    elif phase in ("thaw", "frozen_am") and idx >= 0.20:
        idx = max(idx, 0.50)
    return max(0.0, min(1.0, idx))


def index_status(index: float):
    """Status (label, key) for a wetness index."""
    for threshold, label, key in STATUS_THRESHOLDS:
        if index < threshold:
            return label, key
    return STATUS_THRESHOLDS[-1][1], STATUS_THRESHOLDS[-1][2]


def haversine_distance(lat1, lon1, lat2, lon2):
    """Distance between two points in km (Haversine formula)"""
    R = 6371  # Earth radius in km
    
    lat1, lon1, lat2, lon2 = map(math.radians, [lat1, lon1, lat2, lon2])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    
    a = math.sin(dlat/2)**2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon/2)**2
    c = 2 * math.asin(math.sqrt(a))
    
    return R * c


def parse_gpx(gpx_file):
    """Parse a GPX file and return a list of points [(lat, lon, elevation), ...]"""
    with open(gpx_file, 'r') as f:
        gpx = gpxpy.parse(f)
    
    points = []
    for track in gpx.tracks:
        for segment in track.segments:
            for point in segment.points:
                points.append((point.latitude, point.longitude, point.elevation or 0))
    
    # No tracks — try routes
    if not points:
        for route in gpx.routes:
            for point in route.points:
                points.append((point.latitude, point.longitude, point.elevation or 0))
    
    # No routes — try waypoints
    if not points:
        for point in gpx.waypoints:
            points.append((point.latitude, point.longitude, point.elevation or 0))
    
    return points


def adaptive_sample_km(total_km: float) -> float:
    """Fixed 0.2 km sampling step for maximum accuracy."""
    return 0.3


def sample_points_by_distance(points, sample_km=5.0):
    """
    Pick points every sample_km kilometres.
    Return a list of (lat, lon, elevation, distance_km).
    """
    if not points:
        return []
    
    sampled = [(points[0][0], points[0][1], points[0][2], 0.0)]
    cumulative_distance = 0.0
    last_sample_distance = 0.0
    
    for i in range(1, len(points)):
        lat1, lon1, _ = points[i-1]
        lat2, lon2, elev2 = points[i]
        
        segment_dist = haversine_distance(lat1, lon1, lat2, lon2)
        cumulative_distance += segment_dist
        
        # Travelled another sample_km since the last sampled point
        if cumulative_distance - last_sample_distance >= sample_km:
            sampled.append((lat2, lon2, elev2, cumulative_distance))
            last_sample_distance = cumulative_distance
    
    # Add the last point unless it is too close to the previous one
    last_point = points[-1]
    if cumulative_distance - last_sample_distance > sample_km * 0.3:
        sampled.append((last_point[0], last_point[1], last_point[2], cumulative_distance))
    
    return sampled


# Surfaces not worth analysing (there is no mud on them)
PAVED_SURFACES = {"asphalt", "paved", "concrete", "sett"}

# OSM surface values → the keys the model knows (SURFACE_SOIL_MODIFIERS / PAVED_SURFACES).
# Values that are not listed and not known pass through and get loam-like defaults.
SURFACE_ALIASES = {
    "earth": "ground", "soil": "ground", "clay": "ground",
    "pebblestone": "gravel", "rock": "gravel", "rocks": "gravel", "stone": "gravel", "scree": "gravel",
    "woodchips": "compacted",
    "grass_paver": "grass",
    "chipseal": "asphalt",
    "concrete:plates": "concrete", "concrete:lanes": "concrete",
    "paving_stones": "sett", "cobblestone": "sett", "unhewn_cobblestone": "sett", "bricks": "sett",
    "metal": "paved", "wood": "paved",
}

# tracktype (how firm a track is) when there is no surface tag. From the OSM wiki:
# grade1 solid (paved or heavily compacted) … grade5 soft (soil/sand/grass).
TRACKTYPE_SURFACE = {
    "grade1": "fine_gravel",
    "grade2": "compacted",
    "grade3": "mixed",
    "grade4": "ground",
    "grade5": "grass",
}

# highway types without a surface tag that are paved almost everywhere
_PAVED_BY_DEFAULT = {
    "motorway", "trunk", "primary", "secondary", "tertiary",
    "motorway_link", "trunk_link", "primary_link", "secondary_link", "tertiary_link",
    "residential", "living_street", "cycleway", "pedestrian",
}
# minor roads without a surface tag: often unpaved outside towns (Georgia) → firm dirt road
_MINOR_BY_DEFAULT = {"unclassified", "service", "road"}


def normalize_surface(value: str) -> str:
    v = (value or "").strip().lower().split(";")[0]
    return SURFACE_ALIASES.get(v, v)


class WeatherLimitError(Exception):
    """Open-Meteo hourly/daily limit exhausted — retrying requests is pointless."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason

    def user_message(self) -> str:
        if "Daily" in self.reason:
            when = "завтра"
        else:
            when = f"после {(datetime.now() + timedelta(hours=1)).strftime('%H')}:00"
        return (
            "⏳ Погодный сервис (Open-Meteo) исчерпал лимит запросов.\n"
            f"Попробуй {when}."
        )


def _raise_if_quota_exhausted(resp) -> None:
    """429 from Open-Meteo with an hourly/daily limit → WeatherLimitError (the per-minute one is retried)."""
    try:
        reason = resp.json().get("reason", "")
    except ValueError:
        return
    if "Hourly" in reason or "Daily" in reason:
        logger.warning("Open-Meteo: %s", reason)
        raise WeatherLimitError(reason)


class HTTPStatusError(Exception):
    """A response code that a retry won't fix (4xx other than 429)."""


def _http_get_retry(url, params=None, timeout=60, max_retries=10, base_delay=2):
    """
    GET request with exponential backoff.
    Retries on 429 / 5xx / timeout / network errors; a 4xx other than 429 is the request's
    own fault and raises HTTPStatusError at once.
    max_retries=10: the sleeps add up to ~8 minutes over a chain of failures.
    """
    for attempt in range(max_retries):
        try:
            resp = requests.get(url, params=params, timeout=timeout)
            if resp.status_code == 200:
                return resp
            if resp.status_code == 429:
                _raise_if_quota_exhausted(resp)
            if resp.status_code in (429, 503, 504):
                delay = min(base_delay * (2 ** attempt), 120)
                logger.warning("GET %s HTTP %s, retry %d/%d in %ds",
                               url.split("?")[0], resp.status_code,
                               attempt + 1, max_retries, delay)
                time.sleep(delay)
                continue
            if 400 <= resp.status_code < 500:
                raise HTTPStatusError(f"HTTP {resp.status_code}: {resp.text[:200]}")
            raise Exception(f"HTTP {resp.status_code}: {resp.text[:200]}")
        except (WeatherLimitError, HTTPStatusError):
            raise
        except requests.exceptions.Timeout:
            delay = min(base_delay * (2 ** attempt), 120)
            logger.warning("GET %s timeout, retry %d/%d in %ds",
                           url.split("?")[0], attempt + 1, max_retries, delay)
            time.sleep(delay)
        except Exception as e:
            if attempt < max_retries - 1:
                delay = min(base_delay * (2 ** attempt), 120)
                logger.warning("GET %s: %s, retry %d/%d in %ds",
                               url.split("?")[0], e, attempt + 1, max_retries, delay)
                time.sleep(delay)
            else:
                raise
    raise Exception(f"GET {url.split('?')[0]} did not respond after {max_retries} attempts")


def _simulate_day(temp_mean, rain, snowfall_cm, eto, surface_moisture, snow_cover, wet_index,
                  stage2_days, soil_params, *, wind_speed=None, frost_phase=None):
    """One moisture simulation step (one day).

    stage2_days — counter of consecutive days in Stage 2 (Philip's formula).
    Reset to 0 on returning to Stage 1 or under snow.
    Source: Philip (1957), Stroosnijder (1987).
    DESORPTIVITY [mm/√day] checked against: loam 2–4, sand 5–8, clay 0.5–1.5.

    soil_params keys (besides the base capacity/desorptivity/stage1_ratio):
      eto_factor        — forest canopy × aspect evaporation factor (default 1.0)
      rain_factor       — canopy interception of precipitation (default 1.0)
      snow_factor       — fraction of meltwater reaching the surface (default 1.0)
      degree_day_factor — snowmelt degree-day factor, mm/°C/day (default 3.0);
                          adjusted by aspect: south→4.0, north→1.5 (Rango & Martinec 1995)
      is_forest         — bool, for the Stage 2 wind bonus (wind does not dry under canopy)

    wind_speed — wind speed in m/s (wind_speed_10m_mean from Open-Meteo).
    Used ONLY in Stage 2 at open (non-forest) points: near-surface convection
    speeds up evaporation in the first days of Stage 2 (while the surface is still moist).
    Stage 1 already includes wind via ETO (Penman-Monteith), so there is no double counting.
    Maximum bonus 0.2 mm/day at wind ≥8 m/s, only for the first 5 days of Stage 2.

    wet_index ∈ [0, 1] — exponential memory of recent rain.
    Since the Stage 2 fix (switch to stage2_days), wet_index does NOT take part in the
    evaporation calculation. It is computed and kept as a diagnostic metric (UI, logs).
    """
    DESORPTIVITY      = soil_params["desorptivity"]
    CAPACITY          = soil_params["capacity"]
    STAGE1_THRESHOLD  = CAPACITY * soil_params["stage1_ratio"]
    SNOW_FACTOR       = soil_params.get("snow_factor",       1.0)
    ETO_FACTOR        = soil_params.get("eto_factor",        1.0)
    RAIN_FACTOR       = soil_params.get("rain_factor",       1.0)
    DEGREE_DAY_FACTOR = soil_params.get("degree_day_factor", 3.0)
    IS_FOREST         = soil_params.get("is_forest",         False)

    # Canopy interception of precipitation (forest: −20%)
    rain = rain * RAIN_FACTOR

    snowfall_mm = snowfall_cm * 10
    water_input = rain

    snow_cover += snowfall_mm
    if temp_mean > 0 and snow_cover > 0:
        # Degree-day melt: the factor is adjusted by slope aspect
        # south: 4.0 mm/°C/day, north: 1.5, east/west/flat: 3.0
        # Source: Rango & Martinec (1995)
        melt_potential = temp_mean * DEGREE_DAY_FACTOR
        snow_water     = snow_cover * 0.1   # SWE = 10% of snow depth
        actual_melt    = min(snow_water, melt_potential)
        snow_cover    -= actual_melt * 10
        snow_cover     = max(0, snow_cover)
        water_input   += actual_melt * SNOW_FACTOR

    # Smooth wet_index update
    rain_signal = water_input / (water_input + 5.0) if water_input > 0 else 0.0
    wet_index = min(1.0, wet_index * 0.85 + rain_signal)

    if snow_cover * SNOW_FACTOR > 5:
        evaporation = 0.05
        stage2_days = 0

    elif surface_moisture > STAGE1_THRESHOLD:
        # Stage 1: evaporation is atmosphere-limited (Penman-Monteith).
        # ETO_FACTOR combines: forest canopy (0.35) × aspect (0.6–1.2).
        # Wind is already in ETO — no double counting.
        evaporation = eto * 0.9 * ETO_FACTOR
        stage2_days = 0

    else:
        # Stage 2: evaporation is limited by soil diffusion (Philip 1957)
        # dE(t) = S × (√t − √(t−1)), t — actual days in Stage 2
        stage2_days += 1
        str_factor  = math.sqrt(stage2_days) - math.sqrt(stage2_days - 1)
        evaporation = DESORPTIVITY * str_factor

        # Stage 2 wind bonus: wind speeds up convective evaporation from a moist surface,
        # only at open points (not forest), only for the first 5 days (surface still moist)
        # max +0.2 mm/day at wind ≥8 m/s
        if not IS_FOREST and wind_speed is not None and wind_speed > 4.0 and stage2_days <= 5:
            wind_bonus  = 0.2 * min(1.0, (wind_speed - 4.0) / 4.0)
            evaporation = evaporation + wind_bonus

        # Soil cannot evaporate more than the atmosphere allows (Ritchie 1972):
        # Stage 2 is capped by the Stage 1 potential. Without this, in winter (ETo 0.2–1 mm/day)
        # Philip's formula gave evaporation several times higher than physically possible.
        evaporation = min(evaporation, eto * 0.9 * ETO_FACTOR)

    if frost_phase == "frozen":
        evaporation *= 0.3   # from ice — sublimation only

    evaporation       = min(evaporation, surface_moisture)
    surface_moisture  = surface_moisture + water_input - evaporation
    surface_moisture  = max(0, min(surface_moisture, CAPACITY))

    # Gravity drainage of the excess above field capacity.
    # Over frozen ground water has nowhere to go — no drainage (under snow the ground is usually unfrozen).
    field_capacity = CAPACITY * soil_params.get("field_capacity_ratio", 1.0)
    if frost_phase in (None, "snow") and surface_moisture > field_capacity:
        surface_moisture -= (surface_moisture - field_capacity) * soil_params.get("drainage_rate", 0.0)

    return surface_moisture, snow_cover, wet_index, stage2_days


def simulate_moisture(weather_data, soil_params):
    """Simulate surface-layer moisture over historical data."""
    daily = weather_data["daily"]
    surface_moisture = 0.0
    snow_cover = 0.0
    wet_index = 0.0
    stage2_days = 0

    winds = daily.get("wind_speed_10m_mean") or []
    tmaxs = daily.get("temperature_2m_max") or []
    frost, phase = (0.0, 0.0), None
    index_history = []

    for i in range(len(daily["time"])):
        wind_speed = (winds[i] if i < len(winds) else None) or None
        temp_mean = daily["temperature_2m_mean"][i] or 0
        t_max = tmaxs[i] if i < len(tmaxs) else None
        frost, phase = _update_frost(frost, temp_mean, snow_cover, t_max)
        surface_moisture, snow_cover, wet_index, stage2_days = _simulate_day(
            temp_mean=temp_mean,
            rain=daily["rain_sum"][i] or 0,
            snowfall_cm=daily["snowfall_sum"][i] or 0,
            eto=daily["et0_fao_evapotranspiration"][i] or 0,
            surface_moisture=surface_moisture,
            snow_cover=snow_cover,
            wet_index=wet_index,
            stage2_days=stage2_days,
            soil_params=soil_params,
            wind_speed=wind_speed,
            frost_phase=phase,
        )
        index_history.append(wetness_index(surface_moisture, soil_params["capacity"],
                                           soil_params, phase))

    index = wetness_index(surface_moisture, soil_params["capacity"], soil_params, phase)
    status_label, status_key = index_status(index)
    return {
        "moisture": surface_moisture,
        "capacity": soil_params["capacity"],
        "wet_index": wet_index,
        "snow_cover": snow_cover,
        "stage2_days": stage2_days,
        # Last day already included in the state; the forecast starts from the next one
        "last_date": daily["time"][-1] if daily["time"] else None,
        "frost": frost,
        "phase": phase,
        "index": index,
        "index_history": index_history,   # index per history day, for comparison with Open-Meteo
        "status_label": status_label,
        "status_key": status_key,
    }


def simulate_forecast(initial_state, forecast_data, soil_params):
    """Simulate over the weather forecast; returns per-day results."""
    daily = forecast_data["daily"]
    surface_moisture = initial_state["moisture"]
    snow_cover = initial_state.get("snow_cover", 0)
    wet_index = initial_state.get("wet_index", 0.0)
    stage2_days = initial_state.get("stage2_days", 0)
    last_date   = initial_state.get("last_date")
    frost       = tuple(initial_state.get("frost") or (0.0, 0.0))

    winds   = daily.get("wind_speed_10m_mean") or []
    results = []

    for i in range(len(daily["time"])):
        # Skip days already run through history (usually today)
        if last_date is not None and daily["time"][i] <= last_date:
            continue
        # daily mean, as in the history; (max+min)/2 only as a fallback
        means = daily.get("temperature_2m_mean") or []
        temp_mean = means[i] if i < len(means) and means[i] is not None else \
            ((daily["temperature_2m_max"][i] or 0) + (daily["temperature_2m_min"][i] or 0)) / 2
        wind_speed = (winds[i] if i < len(winds) else None) or None
        frost, phase = _update_frost(frost, temp_mean, snow_cover, daily["temperature_2m_max"][i])
        surface_moisture, snow_cover, wet_index, stage2_days = _simulate_day(
            temp_mean=temp_mean,
            rain=daily["rain_sum"][i] or 0,
            snowfall_cm=daily["snowfall_sum"][i] or 0,
            eto=daily["et0_fao_evapotranspiration"][i] or 0,
            surface_moisture=surface_moisture,
            snow_cover=snow_cover,
            wet_index=wet_index,
            stage2_days=stage2_days,
            soil_params=soil_params,
            wind_speed=wind_speed,
            frost_phase=phase,
        )
        results.append({
            "date": daily["time"][i],
            "moisture": surface_moisture,
            "capacity": soil_params["capacity"],
            "index": wetness_index(surface_moisture, soil_params["capacity"], soil_params, phase),
            "phase": phase,
            "rain": daily["rain_sum"][i] or 0,
            "wet_index": wet_index,
            "snow_cover": snow_cover,
        })

    return results


# How the OSM surface affects the simulation physics:
# capacity_mult     — water retention relative to loam (dirt=1.0, ~35–45% VWC)
#                     gravel ~3–5% VWC → 0.15; sand ~10–25% VWC → 0.40
#                     Source: Cornell NRCCA, Oklahoma State Extension, IAEA TCS-30
# desorptivity_mult — Stage 2 drying rate (Philip sorptivity)
#                     sand S≈4 mm·s⁻¹/², loam S≈1, clay S≈0.1; gravel free-draining
#                     Source: Leeds-Harrison et al. (1994), Youngs (1968)
# snow_factor       — fraction of snow_cover that actually blocks evaporation
#                     = 1 − runoff_coeff (Rational Method / USDA TR-55)
#                     gravel C≈0.7 → snow_factor≈0.25; bare soil C≈0.35 → snow_factor≈0.75
#                     Source: USDA TR-55 Table 2-2a, California Water Boards
SURFACE_SOIL_MODIFIERS = {
    "asphalt":      {"capacity_mult": 0.15, "desorptivity_mult": 4.0,  "snow_factor": 0.1},
    "paved":        {"capacity_mult": 0.15, "desorptivity_mult": 4.0,  "snow_factor": 0.1},
    "concrete":     {"capacity_mult": 0.15, "desorptivity_mult": 4.0,  "snow_factor": 0.1},
    "gravel":       {"capacity_mult": 0.15, "desorptivity_mult": 4.5,  "snow_factor": 0.25},
    "fine_gravel":  {"capacity_mult": 0.20, "desorptivity_mult": 3.5,  "snow_factor": 0.25},
    "compacted":    {"capacity_mult": 0.55, "desorptivity_mult": 1.4,  "snow_factor": 0.45},
    "dirt":         {"capacity_mult": 1.0,  "desorptivity_mult": 1.0,  "snow_factor": 0.75},
    "ground":       {"capacity_mult": 1.0,  "desorptivity_mult": 1.0,  "snow_factor": 0.75},
    "unpaved":      {"capacity_mult": 1.0,  "desorptivity_mult": 1.0,  "snow_factor": 0.75},
    "grass":        {"capacity_mult": 1.10, "desorptivity_mult": 0.85, "snow_factor": 1.0},
    "sand":         {"capacity_mult": 0.40, "desorptivity_mult": 3.0,  "snow_factor": 0.65},
    "mud":          {"capacity_mult": 1.30, "desorptivity_mult": 0.65, "snow_factor": 1.0},
    # tracktype=grade3 without a surface tag: a mix of hard and soft materials
    "mixed":        {"capacity_mult": 0.80, "desorptivity_mult": 1.2,  "snow_factor": 0.6},
}


OVERPASS_URL = "https://overpass-api.de/api/interpreter"
OVERPASS_STATUS_URL = "https://overpass-api.de/api/status"
OVERPASS_FALLBACK_URLS = [
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]
_OVERPASS_HEADERS = {"User-Agent": "CheckRouteBot/1.0 (trail moisture analysis)"}
_OVERPASS_RETRY_CODES = {400, 406, 502, 503, 504}

# OSM highway types that are implicitly paved even without a surface tag


def _overpass_wait_for_slot(timeout: int = 60) -> bool:
    """
    Check Overpass API status and wait for a free slot.
    Returns True if a slot is available or the status page is unreachable (optimistic).
    Returns False only if the server explicitly asks to wait and the timeout has expired.
    """
    deadline = time.time() + timeout
    consecutive_failures = 0
    while time.time() < deadline:
        try:
            resp = requests.get(OVERPASS_STATUS_URL, timeout=5, headers=_OVERPASS_HEADERS)
            if resp.status_code != 200:
                consecutive_failures += 1
                if consecutive_failures >= 3:
                    logger.warning(
                        "Overpass status page unavailable (%d attempts, HTTP %s), continuing",
                        consecutive_failures, resp.status_code,
                    )
                    return True
                time.sleep(2)
                continue
            consecutive_failures = 0
            text = resp.text
            if "available now" in text:
                return True
            m = re.search(r"Slot available after: (\S+)", text)
            if m:
                try:
                    slot_time = datetime.fromisoformat(m.group(1).rstrip("Z"))
                    wait = max(0, (slot_time - datetime.utcnow()).total_seconds()) + 1
                    logger.info("Overpass: slot in %.0fs, waiting...", wait)
                    time.sleep(min(wait, deadline - time.time()))
                    continue
                except ValueError:
                    pass
            # Unknown response format — continue optimistically
            logger.warning("Overpass status not recognised, continuing: %.150s", text[:150])
            return True
        except Exception as e:
            consecutive_failures += 1
            logger.warning("Overpass status check failed (%d): %s", consecutive_failures, e)
            if consecutive_failures >= 3:
                logger.warning("Overpass status unavailable, proceeding with the request")
                return True
            time.sleep(3)
    return False


def _overpass_post(query: str, timeout: int) -> requests.Response:
    """POST request to Overpass; on server errors tries the fallback servers."""
    urls = [OVERPASS_URL] + OVERPASS_FALLBACK_URLS
    last_resp = None
    last_exc = None
    for url in urls:
        try:
            resp = requests.post(url, data={"data": query}, timeout=timeout,
                                 headers=_OVERPASS_HEADERS)
            if resp.status_code == 200:
                # Some mirrors, when broken, return 200 with an HTML error page
                # instead of JSON — treat it as a server failure and move to the next one.
                try:
                    resp.parsed = resp.json()     # parsed once; callers read .parsed
                    return resp
                except ValueError:
                    m = re.search(r"Error</strong>:\s*([^<]+)", resp.text)
                    reason = m.group(1).strip() if m else resp.text[:150]
                    last_exc = ValueError(f"Overpass {url} returned non-JSON: {reason}")
                    logger.warning("Overpass %s returned 200 but not JSON (%s), trying the next one",
                                   url, reason)
                    continue
            if resp.status_code not in _OVERPASS_RETRY_CODES:
                return resp
            last_resp = resp
            logger.warning("Overpass %s returned HTTP %s, trying the next one", url, resp.status_code)
        except Exception as e:
            last_exc = e
            logger.warning("Overpass %s unavailable: %s, trying the next one", url, e)
    if last_resp is not None:
        return last_resp
    raise last_exc


def _dist_to_polyline_m(lat: float, lon: float, geom: list) -> float:
    """Distance from a point to a polyline (way geometry), metres. Local equirectangular
    projection — exact enough within the 30 m search radius."""
    k = math.cos(math.radians(lat)) * 111_320.0
    px, py = 0.0, 0.0
    pts = [((n["lon"] - lon) * k, (n["lat"] - lat) * 111_320.0) for n in geom]
    if len(pts) == 1:
        return math.hypot(*pts[0])
    best = float("inf")
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        dx, dy = x2 - x1, y2 - y1
        L2 = dx * dx + dy * dy
        t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / L2))
        best = min(best, math.hypot(x1 + t * dx - px, y1 + t * dy - py))
    return best


# Ways this much farther than the nearest one still count as "the same road"
# (overlapping or doubled ways, GPS offset of the track).
SAME_ROAD_M = 6.0


def way_surface(tags: dict):
    """Surface of a way from its tags: surface → tracktype → highway type.
    Returns (surface, source) or (None, None) when the tags say nothing."""
    if tags.get("surface"):
        return normalize_surface(tags["surface"]), "surface"
    if tags.get("tracktype") in TRACKTYPE_SURFACE:
        return TRACKTYPE_SURFACE[tags["tracktype"]], "tracktype"
    hw = tags.get("highway")
    if hw in _PAVED_BY_DEFAULT:
        return "asphalt", "highway"
    if hw in _MINOR_BY_DEFAULT:
        return "compacted", "highway"
    return None, None


def _find_surface_for_point(lat: float, lon: float, ways: list, radius_m: float) -> str:
    """Surface at a track point from preloaded OSM ways with geometry.

    The nearest way (by distance to its line, not to its nodes) is the road we are on.
    Ways within SAME_ROAD_M of it are treated as the same road, and the most specific
    tag among them wins (surface > tracktype > highway type). A farther road never
    overrides the nearest one — a tagged highway next to an untagged track is not the track.
    Nothing nearby, or no informative tags → "ground"."""
    nearby = []
    for el in ways:
        geom = el.get("geometry") or []
        if not geom:
            continue
        d = _dist_to_polyline_m(lat, lon, geom)
        if d <= radius_m:
            nearby.append((d, el))
    if not nearby:
        return "ground"

    nearby.sort(key=lambda x: x[0])
    same = [el for d, el in nearby if d <= nearby[0][0] + SAME_ROAD_M]
    rank = {"surface": 0, "tracktype": 1, "highway": 2}
    best = None
    for el in same:
        surf, src = way_surface(el.get("tags", {}))
        if surf and (best is None or rank[src] < rank[best[1]]):
            best = (surf, src)
    if best is None:
        logger.debug("_find_surface (%.5f, %.5f) highway=%s → ground", lat, lon,
                     [el.get("tags", {}).get("highway") for el in same])
        return "ground"
    return best[0]


def _nearest_highway(lat: float, lon: float, ways: list, radius_m: float):
    """OSM highway type of the nearest way within radius_m (None when nothing is near)."""
    best = None
    for el in ways:
        geom = el.get("geometry") or []
        if not geom:
            continue
        d = _dist_to_polyline_m(lat, lon, geom)
        if d <= radius_m and (best is None or d < best[0]):
            best = (d, el.get("tags", {}).get("highway"))
    return best[1] if best else None


# Track points are ~300 m apart, while Open-Meteo models compute precipitation on
# 7–11 km cells. Temperature is adjusted for the elevation of each coordinate, so we group
# no coarser than ~1 km (0.01°): precipitation is not lost, terrain effects on temperature are kept,
# and there are ~3x fewer requests (and less Open-Meteo quota used).
WEATHER_CELL_DEG = 0.01


def _group_by_cell(lat_lon_pairs: list, cell_deg: float = WEATHER_CELL_DEG):
    """Return (a representative of each cell, the cell index for each point).
    The representative is the first track point in the cell, not the cell centre: this way
    the elevation (and the temperature correction) is taken on the track itself."""
    cells, cell_of, index = [], {}, []
    for lat, lon in lat_lon_pairs:
        key = (round(lat / cell_deg), round(lon / cell_deg))
        if key not in cell_of:
            cell_of[key] = len(cells)
            cells.append((lat, lon))
        index.append(cell_of[key])
    return cells, index


# ── Weather cache ──────────────────────────────────────────────────────────────
# Per ~1 km cell (see _group_by_cell) the model needs HISTORY_DAYS of daily weather
# up to today, the forecast for the next days and the precipitation of the next hours.
#
#   history  — days older than RECENT_DAYS: final, stored per cell and never refetched;
#              each day only the missing days are fetched (archive API).
#   recent   — the last RECENT_DAYS, today and FORECAST_DAYS ahead, daily and hourly,
#              in one forecast-API request (past_days/forecast_days).
#              Recent days are still revised by Open-Meteo and the forecast changes,
#              so this part is refetched after RECENT_TTL_S.
#
# Open-Meteo counts every location (and every ~2 weeks of data) as a call; before this,
# each refresh refetched 45 days of history — ~5 calls per cell, now ~1.
RECENT_DAYS = 7
FORECAST_DAYS = 7
RECENT_TTL_S = int(os.getenv("WEATHER_RECENT_TTL_MIN", "60")) * 60
RECENT_STALE_S = 6 * 3600       # an older file is still used when Open-Meteo fails
HISTORY_KEEP_DAYS = 90
# History source. "historical" — the Historical Forecast API: archived runs of the same
# high-resolution models (ICON/ECMWF IFS, ~7–9 km) as the forecast, so history, recent
# days and forecast come from one model family without a seam. "archive" — ERA5-based
# reanalysis (~25 km): colder and snowier than the forecast models in the mountains here.
HISTORY_SOURCE = os.getenv("WEATHER_HISTORY_SOURCE", "historical")
HISTORY_URLS = {
    "historical": "https://historical-forecast-api.open-meteo.com/v1/forecast",
    "archive": "https://archive-api.open-meteo.com/v1/archive",
}
WEATHER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache", "weather")

DAILY_VARS = [
    "temperature_2m_mean", "temperature_2m_max", "temperature_2m_min",
    "rain_sum", "snowfall_sum", "et0_fao_evapotranspiration", "wind_speed_10m_mean",
]
# Hourly: precipitation for the "raining now" check and the weather along the ride
# (temperature, precipitation, wind) at the time each point is reached — see ride_weather.py.
HOURLY_VARS = ["rain", "showers", "snowfall", "precipitation", "temperature_2m",
               "apparent_temperature", "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m",
               "cloud_cover", "precipitation_probability",
               # road wetness (road_wetness.py): drying, dew, snow on the roadside
               "dew_point_2m", "shortwave_radiation", "direct_radiation", "diffuse_radiation",
               "snow_depth", "surface_pressure"]
MAX_LOCATIONS_PER_REQUEST = 50


def _cell_key(lat: float, lon: float) -> str:
    return f"{round(lat / WEATHER_CELL_DEG)}_{round(lon / WEATHER_CELL_DEG)}"


def _read_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_json(path: str, value) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # thread id too: concurrent requests in one process may write the same cell
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(value, f)
        os.replace(tmp, path)
    except OSError as e:
        logger.warning("weather cache write failed: %s", e)


def _om_batch(url: str, cells: list, params: dict) -> list:
    """Open-Meteo request for many locations (chunked); responses in the same order."""
    out = []
    for i in range(0, len(cells), MAX_LOCATIONS_PER_REQUEST):
        chunk = cells[i:i + MAX_LOCATIONS_PER_REQUEST]
        data = _http_get_retry(url, params={
            "latitude": ",".join(str(lat) for lat, _ in chunk),
            "longitude": ",".join(str(lon) for _, lon in chunk),
            "timezone": "auto",
            "wind_speed_unit": "ms",          # the model works in m/s (default is km/h)
            **params,
        }, timeout=60).json()
        out.extend(data if isinstance(data, list) else [data])
    return out


# Parsed recent-weather files by path: (mtime, data). One analysis reads the same cells
# three times (history, rain now, forecast), and ride / road-day requests read them again;
# ~250 KB of Python objects per cell, bounded. The data is shared: callers must not mutate it.
_RECENT_MEMO_MAX = 150
_recent_memo: "OrderedDict[str, tuple]" = OrderedDict()
_recent_memo_lock = threading.Lock()
# one Open-Meteo fetch of missing cells at a time: two analyses missing the same cells
# would otherwise both pay quota for them
_recent_fetch_lock = threading.Lock()


def _recent_read(path: str, max_age_s: float):
    """Cached file if younger than max_age_s (None otherwise), through the memo."""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    if time.time() - mtime >= max_age_s:
        return None
    with _recent_memo_lock:
        hit = _recent_memo.get(path)
        if hit and hit[0] == mtime:
            _recent_memo.move_to_end(path)
            return hit[1]
    data = _read_json(path)
    if data is not None:
        with _recent_memo_lock:
            _recent_memo[path] = (mtime, data)
            while len(_recent_memo) > _RECENT_MEMO_MAX:
                _recent_memo.popitem(last=False)
    return data


def _recent_for_cells(cells: list) -> list:
    """Recent days + forecast + next hours per cell, cached for RECENT_TTL_S. When Open-Meteo
    fails, falls back to an older cached file (up to RECENT_STALE_S) rather than failing."""
    # version in the name: v2 wind in m/s, v3 full hourly forecast, v4 apparent temperature,
    # v5 cloud cover and precipitation probability, v6 radiation / dew point / snow depth
    paths = [os.path.join(WEATHER_DIR, f"recent6_{_cell_key(lat, lon)}.json") for lat, lon in cells]
    out = [_recent_read(p, RECENT_TTL_S) for p in paths]
    missing = [i for i, d in enumerate(out) if d is None]
    if missing:
        with _recent_fetch_lock:
            # another thread may have fetched them while we waited
            for i in missing:
                out[i] = _recent_read(paths[i], RECENT_TTL_S)
            missing = [i for i, d in enumerate(out) if d is None]
            if missing:
                try:
                    fresh = _om_batch("https://api.open-meteo.com/v1/forecast", [cells[i] for i in missing], {
                        "daily": ",".join(DAILY_VARS),
                        "hourly": ",".join(HOURLY_VARS),
                        "past_days": RECENT_DAYS,
                        "forecast_days": FORECAST_DAYS + 1,
                    })
                except Exception:
                    stale = [_recent_read(paths[i], RECENT_STALE_S) for i in missing]
                    if any(d is None for d in stale):
                        raise
                    logger.warning("weather recent: fetch failed, using cached data up to %d h old",
                                   RECENT_STALE_S // 3600)
                    fresh = stale
                else:
                    for i, d in zip(missing, fresh):
                        _write_json(paths[i], d)
                for i, d in zip(missing, fresh):
                    out[i] = d
    logger.info("weather recent: %d cells, %d from cache", len(cells), len(cells) - len(missing))
    return out


def _hist_path(cell) -> str:
    return os.path.join(WEATHER_DIR, f"hist_{HISTORY_SOURCE}_{_cell_key(*cell)}.json")


def _history_for_cells(cells: list, need: list) -> list:
    """Final daily history per cell: {date: {var: value}} covering need[i] = (start, end)
    (inclusive ISO dates). Missing days are fetched from the archive API, grouped by range."""
    hist = [(_read_json(_hist_path(c)) or {}) for c in cells]
    gaps = defaultdict(list)          # (start, end) → cell indexes
    for i, (start, end) in enumerate(need):
        d0 = datetime.fromisoformat(start).date()
        days = [(d0 + timedelta(n)).isoformat()
                for n in range((datetime.fromisoformat(end).date() - d0).days + 1)]
        missing = [d for d in days if d not in hist[i]]
        if missing:
            gaps[(missing[0], missing[-1])].append(i)
    fetched = 0
    for (start, end), idxs in gaps.items():
        resp = _om_batch(HISTORY_URLS[HISTORY_SOURCE], [cells[i] for i in idxs], {
            "daily": ",".join(DAILY_VARS), "start_date": start, "end_date": end,
        })
        for i, d in zip(idxs, resp):
            daily = d.get("daily") or {}
            for k, date in enumerate(daily.get("time") or []):
                hist[i][date] = {v: (daily.get(v) or [None] * (k + 1))[k] for v in DAILY_VARS}
            keep_from = (datetime.fromisoformat(need[i][1]).date() - timedelta(HISTORY_KEEP_DAYS)).isoformat()
            hist[i] = {dt: v for dt, v in hist[i].items() if dt >= keep_from}
            _write_json(_hist_path(cells[i]), hist[i])
            fetched += 1
    logger.info("weather history: %d cells, %d updated in %d requests", len(cells), fetched, len(gaps))
    return hist


def _cell_today(recent: dict) -> str:
    """Local "today" of a cell: the first day after the RECENT_DAYS past days."""
    return recent["daily"]["time"][RECENT_DAYS]


def _as_daily(rows: list) -> dict:
    """[(date, {var: value}), ...] → Open-Meteo-like {"time": [...], var: [...]}."""
    return {"time": [d for d, _ in rows], **{v: [r.get(v) for _, r in rows] for v in DAILY_VARS}}


def fetch_weather_data_batch(lat_lon_pairs: list, days_back: int = HISTORY_DAYS) -> list:
    """Daily weather for each point from today − days_back to today (inclusive), in the
    Open-Meteo response shape ({"daily": {...}, "utc_offset_seconds"})."""
    cells, index = _group_by_cell(lat_lon_pairs)
    recent = _recent_for_cells(cells)
    spans = []                      # per cell: (first day, last history day)
    for r in recent:
        today = datetime.fromisoformat(_cell_today(r)).date()
        spans.append(((today - timedelta(days_back)).isoformat(),
                      (today - timedelta(RECENT_DAYS + 1)).isoformat()))
    need = [(a, b) for a, b in spans if a <= b]
    hist_list = iter(_history_for_cells([c for c, (a, b) in zip(cells, spans) if a <= b], need)) \
        if need else iter(())
    per_cell = []
    for r, (start, hist_end) in zip(recent, spans):
        h = next(hist_list) if start <= hist_end else {}
        today = _cell_today(r)
        rd = r["daily"]
        rows = sorted((d, v) for d, v in h.items() if start <= d <= hist_end)
        rows += [(d, {v: rd[v][k] for v in DAILY_VARS})
                 for k, d in enumerate(rd["time"]) if start <= d <= today]
        per_cell.append({"daily": _as_daily(rows), "utc_offset_seconds": r.get("utc_offset_seconds", 0)})
    return [per_cell[i] for i in index]


def fetch_forecast_batch(lat_lon_pairs: list, days_ahead: int = FORECAST_DAYS) -> list:
    """Daily forecast for each point from today to today + days_ahead (today is included;
    simulate_forecast skips the days already covered by the history)."""
    cells, index = _group_by_cell(lat_lon_pairs)
    per_cell = []
    for r in _recent_for_cells(cells):
        today = _cell_today(r)
        rd = r["daily"]
        rows = [(d, {v: rd[v][k] for v in DAILY_VARS}) for k, d in enumerate(rd["time"]) if d >= today]
        per_cell.append({"daily": _as_daily(rows[:days_ahead + 1]),
                         "utc_offset_seconds": r.get("utc_offset_seconds", 0)})
    return [per_cell[i] for i in index]


# ── Second opinion: soil moisture from the Open-Meteo model ───────────────────
# Weather models (ICON/ECMWF/GFS) compute soil moisture themselves, on a ~10 km grid.
# Their absolute values are on their own scale, so we don't compare m³/m³ with our index
# but "how wet today is relative to the last 45 days" — a percentile.
SOIL_REF_CELL_DEG = 0.1


def _percentile_of_last(values: list):
    """Share of previous values below the last one, % (None — too little data)."""
    vals = [v for v in values if v is not None]
    if len(vals) < 10:
        return None
    last, past = vals[-1], vals[:-1]
    return round(100 * sum(1 for v in past if v < last) / len(past))


def fetch_soil_reference(lat_lon_pairs: list, days_back: int = HISTORY_DAYS,
                         days_ahead: int = 7) -> list:
    """Per point: {"by_date": {date: daily mean moisture of the 1–3 cm layer, m³/m³},
    "today": the "today" date in the point's time zone, "soil_t_min_today": min soil t at 6 cm
    today} (or None). History — days_back days, forecast — days_ahead days."""
    if not lat_lon_pairs:
        return []
    cells, index = _group_by_cell(lat_lon_pairs, SOIL_REF_CELL_DEG)
    params = {
        "latitude": ",".join(str(lat) for lat, lon in cells),
        "longitude": ",".join(str(lon) for lat, lon in cells),
        "hourly": "soil_moisture_1_to_3cm,soil_temperature_6cm",
        "past_days": days_back,
        "forecast_days": days_ahead,
        "temporal_resolution": "hourly_6",
        "timezone": "auto",
    }
    data = _http_get_retry("https://api.open-meteo.com/v1/forecast", params=params,
                           timeout=60, max_retries=3).json()
    data = data if isinstance(data, list) else [data]

    per_cell = []
    for d in data:
        h = d.get("hourly") or {}
        by_day = defaultdict(list)
        times = h.get("time") or []
        # "today" in the point's time zone (the server may be in a different one)
        today = (datetime.utcnow() + timedelta(seconds=d.get("utc_offset_seconds", 0))).date().isoformat()
        temps_today = []
        for t, m, temp in zip(times, h.get("soil_moisture_1_to_3cm") or [],
                              h.get("soil_temperature_6cm") or []):
            if m is not None:
                by_day[t[:10]].append(m)
            if t[:10] == today and temp is not None:
                temps_today.append(temp)
        per_cell.append({
            "by_date": {k: sum(v) / len(v) for k, v in by_day.items()},
            "today": today,
            "soil_t_min_today": min(temps_today) if temps_today else None,
        })
    return [per_cell[i] if i < len(per_cell) else None for i in index]


def relative_wetness(value, past: list):
    """How much wetter value is than past values: share of past days that were drier, %.
    A common scale for our model and Open-Meteo (their absolute units differ)."""
    past = [v for v in past if v is not None]
    if value is None or len(past) < 10:
        return None
    return round(100 * sum(1 for v in past if v < value) / len(past))


def om_relative(ref, date: str):
    """Open-Meteo relative wetness for a point on a date (compared with history up to today)."""
    if not ref:
        return None
    past = [v for k, v in ref["by_date"].items() if k < ref["today"]]
    return relative_wetness(ref["by_date"].get(date), past)


def our_relative(index_history: list, index_value):
    """Same for our model: the day's index against the index history (excluding today)."""
    if not index_history:
        return None
    return relative_wetness(index_value, index_history[:-1])


def fetch_soil_reference_for(results: list) -> list:
    """Open-Meteo data for the unpaved points of results (same order); None on failure."""
    try:
        return fetch_soil_reference([(r["lat"], r["lon"]) for r in results])
    except WeatherLimitError:
        return None   # not worth spending the last requests on a second opinion
    except Exception as e:
        logger.warning("soil reference: %s", e)
        return None


AGREE_PCT = 30   # model divergence above this means "disagree"


def soil_second_opinion(results: list, ref: list = None):
    """Compare today's state with the Open-Meteo soil model over the unpaved points.
    ref — result of fetch_soil_reference_for(results) (if None, it is fetched here).
    Returns {"om_pct", "our_pct", "soil_t_min", "agree", "text"} or None."""
    if ref is None:
        ref = fetch_soil_reference_for(results)
    if not ref:
        return None
    om, ours = [], []
    for r, x in zip(results, ref):
        if not r.get("index_history") or not x:
            continue
        o = om_relative(x, x["today"])
        u = _percentile_of_last(r["index_history"])
        if o is not None:
            om.append(o)
        if u is not None:
            ours.append(u)
    if not om or not ours:
        return None
    om_pct, our_pct = round(sum(om) / len(om)), round(sum(ours) / len(ours))
    temps = [x["soil_t_min_today"] for x in ref if x and x["soil_t_min_today"] is not None]
    soil_t_min = min(temps) if temps else None
    agree = abs(om_pct - our_pct) <= AGREE_PCT

    text = (f"🛰 Open-Meteo: почва сегодня влажнее, чем {om_pct}% дней за {HISTORY_DAYS} дн. "
            f"(у нас {our_pct}%) — " + ("сходится" if agree else "расходится"))
    if soil_t_min is not None and soil_t_min <= 0:
        text += f"; почва на 6 см до {soil_t_min:.0f}°C"
    return {"om_pct": om_pct, "our_pct": our_pct, "soil_t_min": soil_t_min,
            "agree": agree, "text": text}


def check_current_rain_batch(lat_lon_pairs: list, threshold_mm: float = 0.3,
                             snow_threshold_cm: float = 0.1) -> tuple:
    """
    Is it precipitating right now or in the next 2 hours (current hour + the next 2).
    Uses the hourly part of the cached recent request (see _recent_for_cells). Rain and
    snow are counted separately: snow below freezing does not soak the ground.
    Returns (is_raining, rain_mm, is_snowing, snow_cm) — averages over cells for 3 hours.
    """
    if not lat_lon_pairs:
        return False, 0.0, False, 0.0
    cells, _ = _group_by_cell(lat_lon_pairs)
    try:
        data = _recent_for_cells(cells)
        now_utc = datetime.utcnow()
        total_rain = total_snow = 0.0
        valid_points = 0
        for point_data in data:
            hourly = point_data.get("hourly", {})
            times = hourly.get("time", [])
            # times in the response are local to the point; find the current hour via its UTC offset
            local_now = now_utc + timedelta(seconds=point_data.get("utc_offset_seconds", 0))
            try:
                cur_idx = times.index(local_now.strftime("%Y-%m-%dT%H:00"))
            except ValueError:
                logger.debug("check_current_rain: hour %s not found", local_now)
                continue

            def window(key):
                vals = hourly.get(key) or []
                return sum(vals[i] or 0 for i in range(cur_idx, min(cur_idx + 3, len(vals))))

            total_rain += window("rain") + window("showers")
            total_snow += window("snowfall")
            valid_points += 1

        if valid_points == 0:
            return False, 0.0, False, 0.0
        rain = total_rain / valid_points
        snow = total_snow / valid_points
        logger.info("check_current_rain: rain %.2f mm, snow %.2f cm (3h) across %d cells",
                    rain, snow, valid_points)
        return rain >= threshold_mm, rain, snow >= snow_threshold_cm, snow
    except WeatherLimitError:
        raise
    except Exception as e:
        logger.warning("check_current_rain_batch error: %s", e)
        return False, 0.0, False, 0.0


def apply_surface_modifiers(soil_params: dict, surface: str,
                            is_forest: bool = False,
                            slope_deg: float = 0.0,
                            aspect_deg: float = None,
                            terrain_slope_deg: float = None,
                            clay_pct: float = None,
                            tpi_m: float = None) -> dict:
    """
    Return a copy of soil_params adjusted for the surface type,
    vegetation canopy, slope and slope aspect.

    is_forest — the point is in a forest (OSM natural=wood / landuse=forest).
    Sources: Horton (1919), Zinke (1967), Oke (1987):
      - desorptivity ×0.5:  Stage 2 dries twice as slowly under canopy
      - eto_factor (forest) = 0.35: 65% of insolation is blocked by the crowns
      - rain_factor = 0.80: 20% of precipitation is intercepted

    slope_deg — trail gradient angle in degrees.
    A steep slope drains faster → lower capacity:
      slope_drainage = 1 + sin(slope) × 1.5
    slope_deg=15° → /1.39, slope_deg=30° → /1.75

    aspect_deg — slope aspect, degrees clockwise from north (from DEM).
    None = flat terrain or unknown aspect → neutral factors.

    Aspect factor formulas (continuous cosine, no binary thresholds):

      eto_aspect   = 1.0 − 0.4 × cos(aspect_rad)
        N (0°)  → 0.60  (less direct sun)
        S (180°)→ 1.40  → clipped to 1.25 (realistic excess over horizontal ETO)
        E/W     → 1.00

      degree_day = 3.0 − 1.5 × cos(aspect_rad)
        N (0°)  → 1.50 mm/°C/day  (snow melts more slowly)
        S (180°)→ 4.50 → clipped to 4.00
        E/W     → 3.00
        Source: Rango & Martinec (1995)

    terrain_slope_deg — terrain slope from DEM (returned by fetch_aspect_batch together with
    the aspect). Used as the weight of the aspect factors instead of the along-track slope_deg,
    because a track can follow a horizontal contour (slope_deg=0°) on a clearly
    aspected slope — in that case the along-track slope would suppress the aspect effect.
    If terrain_slope_deg is not given, falls back to slope_deg.

    tpi_m — topographic position (DEM): elevation minus the mean of a 250 m ring.
    Water runs off ridges and collects in hollows and on valley floors, and a single-point
    bucket model misses that. relief_wetness(): −1 (ridge) … +1 (flat hollow); a hollow
    gets extra water (run-on) and slower drainage (high water table), a ridge the opposite.
    Coefficients are moderate first guesses, not calibrated.
    """
    mods = SURFACE_SOIL_MODIFIERS.get(surface, {"capacity_mult": 1.0, "desorptivity_mult": 1.0, "snow_factor": 1.0})

    # Slope → drainage → capacity (along the track, from GPX)
    slope_drainage = 1.0 + math.sin(math.radians(max(0.0, slope_deg))) * 1.5

    # For the aspect weight use terrain_slope_deg (DEM) if available,
    # otherwise the along-track slope_deg (GPX)
    weight_slope = terrain_slope_deg if terrain_slope_deg is not None else slope_deg

    # Aspect factors (continuous cosine formula)
    if aspect_deg is not None:
        # Smooth fade-out on flat ground: DEM slope=0° → weight=0, slope≥5° → weight=1
        aspect_weight = min(1.0, weight_slope / 5.0)
        cos_a         = math.cos(math.radians(aspect_deg))
        eto_aspect    = 1.0 + aspect_weight * (-0.4 * cos_a)   # 0.6 .. 1.4
        ddf_aspect    = 3.0 + aspect_weight * (-1.5 * cos_a)   # 1.5 .. 4.5
        eto_aspect    = min(1.25, max(0.60, eto_aspect))
        ddf_aspect    = min(4.00, max(1.50, ddf_aspect))
    else:
        eto_aspect = 1.0
        ddf_aspect = 3.0

    # Forest canopy
    if is_forest:
        eto_forest   = 0.35
        rain_factor  = 0.80
        desorpt_mult = 0.5
    else:
        eto_forest   = 1.0
        rain_factor  = 1.0
        desorpt_mult = 1.0

    # Lower bound for eto_factor: even in the least favourable conditions
    # (dense canopy + north-facing slope) evaporation does not drop to zero
    combined_eto = max(0.15, eto_forest * eto_aspect)

    result = {
        **soil_params,
        "capacity":          soil_params["capacity"]     * mods["capacity_mult"] / slope_drainage,
        "desorptivity":      soil_params["desorptivity"] * mods["desorptivity_mult"] * desorpt_mult,
        "snow_factor":       mods.get("snow_factor", 1.0),
        "eto_factor":        combined_eto,   # forest × aspect, ≥ 0.15
        "rain_factor":       rain_factor,
        "degree_day_factor": ddf_aspect,
        "is_forest":         is_forest,
    }

    result = apply_texture(result, clay_pct)
    w = relief_wetness(tpi_m, terrain_slope_deg)
    result["relief_w"] = w
    if w > 0:
        result["rain_factor"] *= 1.0 + RUNON_MAX * w
        result["drainage_rate"] *= 1.0 - HOLLOW_DRAIN_CUT * w
    elif w < 0:
        result["rain_factor"] *= 1.0 + RIDGE_RUNOFF * w
        result["drainage_rate"] *= 1.0 - RIDGE_DRAIN_GAIN * w
    return result


# Relief (TPI) effects, see apply_surface_modifiers
TPI_FULL_M = 15.0         # |TPI| at which the effect is full
HOLLOW_FLAT_DEG = 15.0    # a steep valley floor is a stream channel: water runs through
RUNON_MAX = 0.4           # hollow: up to +40% water from the surrounding slopes
HOLLOW_DRAIN_CUT = 0.5    # hollow: drainage up to 2x slower
RIDGE_RUNOFF = 0.15       # ridge: up to −15% water (runs off)
RIDGE_DRAIN_GAIN = 0.2    # ridge: drainage up to +20%


def relief_wetness(tpi_m, terrain_slope_deg=None) -> float:
    """−1 (ridge) … 0 (neutral / unknown) … +1 (flat hollow)."""
    if tpi_m is None:
        return 0.0
    w = max(-1.0, min(1.0, -tpi_m / TPI_FULL_M))
    if w > 0 and terrain_slope_deg is not None:
        w *= 1.0 - min(1.0, terrain_slope_deg / HOLLOW_FLAT_DEG)
    return round(w, 2)


def _point_in_polygon(lat: float, lon: float, nodes: list) -> bool:
    """
    Ray-casting point-in-polygon test.
    nodes — list of {'lat': ..., 'lon': ...} from an OSM way geometry.
    """
    inside = False
    n = len(nodes)
    j = n - 1
    for i in range(n):
        yi, xi = nodes[i]["lat"], nodes[i]["lon"]
        yj, xj = nodes[j]["lat"], nodes[j]["lon"]
        dy = yj - yi
        if dy == 0:
            j = i
            continue
        if ((yi > lat) != (yj > lat)) and (lon < (xj - xi) * (lat - yi) / dy + xi):
            inside = not inside
        j = i
    return inside


def _fetch_surface_and_forest_batch_net(lat_lon_pairs: list):
    """
    ONE Overpass query for all points: surfaces (highway around:30) +
    forest canopy (natural=wood / landuse=forest within the route bbox).

    Returns (surfaces: List[str], forest_flags: List[bool], highways: List[str | None]) in the
    same order; highways — the OSM highway type of the nearest road (a proxy for traffic).

    Merging two queries into one halves the load on Overpass —
    critical for /batch, where 6 routes × 2 queries = 12 calls → rate limit.
    With the merged query: 6 calls → within the limit.
    """
    if not lat_lon_pairs:
        return [], [], []

    lats = [lat for lat, lon in lat_lon_pairs]
    lons = [lon for lat, lon in lat_lon_pairs]
    bbox = f"{min(lats)-0.01},{min(lons)-0.01},{max(lats)+0.01},{max(lons)+0.01}"

    # Highway section: around:30 for each point
    highway_clauses = "".join(
        f"way(around:30,{lat},{lon})[highway];"
        for lat, lon in lat_lon_pairs
    )

    # Merged query:
    # .hways — highway ways for surface detection
    # .forest_rels — forest relations (large forests mapped as relations)
    # .fways — forest ways (direct + member ways of the relations)
    # The final union returns both sets in one response
    query = f"""[out:json][timeout:120];
({highway_clauses})->.hways;
(
  relation[natural=wood]({bbox});
  relation[landuse=forest]({bbox});
)->.forest_rels;
(
  way[natural=wood]({bbox});
  way[landuse=forest]({bbox});
  way(r.forest_rels);
)->.fways;
(.hways; .fways;);
out body geom;"""

    if not _overpass_wait_for_slot(timeout=120):
        logger.warning("fetch_surface_and_forest_batch: no Overpass slot → error/False")
        return ["error"] * len(lat_lon_pairs), [False] * len(lat_lon_pairs), [None] * len(lat_lon_pairs)

    elements = None
    for attempt in range(5):
        try:
            resp = _overpass_post(query, timeout=120)
        except Exception as e:
            delay = min(5 * (attempt + 1), 60)
            logger.warning("fetch_surface_and_forest_batch exception attempt %d: %s, retry in %ds",
                           attempt + 1, e, delay)
            time.sleep(delay)
            continue

        if resp.status_code == 429:
            if not _overpass_wait_for_slot(timeout=120):
                return ["error"] * len(lat_lon_pairs), [False] * len(lat_lon_pairs), [None] * len(lat_lon_pairs)
            continue
        if resp.status_code in (502, 503, 504):
            delay = min(5 * (attempt + 1), 60)
            logger.warning("fetch_surface_and_forest_batch HTTP %s, retry in %ds", resp.status_code, delay)
            time.sleep(delay)
            continue
        if resp.status_code != 200:
            logger.warning("fetch_surface_and_forest_batch HTTP %s → error/False", resp.status_code)
            return ["error"] * len(lat_lon_pairs), [False] * len(lat_lon_pairs), [None] * len(lat_lon_pairs)

        elements = resp.parsed.get("elements", [])
        break

    if elements is None:
        return ["error"] * len(lat_lon_pairs), [False] * len(lat_lon_pairs), [None] * len(lat_lon_pairs)

    # Split by presence of the highway tag
    highway_elements = [el for el in elements if "highway" in el.get("tags", {})]
    forest_elements  = [el for el in elements if "highway" not in el.get("tags", {})]

    # Surfaces: reuse the existing _find_surface_for_point logic
    surfaces = [
        _find_surface_for_point(lat, lon, highway_elements, radius_m=30)
        for lat, lon in lat_lon_pairs
    ]

    highways = [_nearest_highway(lat, lon, highway_elements, radius_m=30) for lat, lon in lat_lon_pairs]

    # Forest canopy: polygons from forest_elements (at least 3 nodes)
    polygons = [el["geometry"] for el in forest_elements if len(el.get("geometry", [])) >= 3]
    if polygons:
        forest_flags = [
            any(_point_in_polygon(lat, lon, poly) for poly in polygons)
            for lat, lon in lat_lon_pairs
        ]
        logger.info(
            "fetch_surface_and_forest_batch: %d highway ways, %d forest polygons, "
            "%d/%d points in forest",
            len(highway_elements), len(polygons), sum(forest_flags), len(lat_lon_pairs),
        )
    else:
        forest_flags = [False] * len(lat_lon_pairs)
        logger.info(
            "fetch_surface_and_forest_batch: %d highway ways, no forest polygons in bbox",
            len(highway_elements),
        )

    return surfaces, forest_flags, highways


def fetch_forest_flags_batch(lat_lon_pairs: list) -> list:
    """
    Check for forest canopy (OSM natural=wood / landuse=forest)
    at each route point. One batch query over the bbox of the whole route.

    Returns a list of bool in the same order as the input points.
    On an Overpass error returns all-False (no forest modifiers),
    which does not break the simulation.
    """
    if not lat_lon_pairs:
        return []

    lats = [lat for lat, lon in lat_lon_pairs]
    lons = [lon for lat, lon in lat_lon_pairs]
    # bbox with a small margin to catch polygons on the edge
    bbox = f"{min(lats)-0.01},{min(lons)-0.01},{max(lats)+0.01},{max(lons)+0.01}"

    # We query:
    # 1. Directly tagged ways (small shelterbelts, urban woods)
    # 2. Relations — large forests (Russia, Scandinavia, Belarus)
    #    → recursively expanded into member ways to get the geometry
    query = f"""[out:json][timeout:90];
(
  relation[natural=wood]({bbox});
  relation[landuse=forest]({bbox});
)->.forest_rels;
(
  way[natural=wood]({bbox});
  way[landuse=forest]({bbox});
  way(r.forest_rels);
);
out body geom;"""

    if not _overpass_wait_for_slot(timeout=90):
        logger.warning("fetch_forest_flags_batch: no Overpass slot → all False")
        return [False] * len(lat_lon_pairs)

    elements = None
    for attempt in range(5):
        try:
            resp = _overpass_post(query, timeout=90)
        except Exception as e:
            delay = min(5 * (attempt + 1), 30)
            logger.warning("fetch_forest_flags_batch exception attempt %d: %s, retry in %ds",
                           attempt + 1, e, delay)
            time.sleep(delay)
            continue

        if resp.status_code == 429:
            if not _overpass_wait_for_slot(timeout=90):
                return [False] * len(lat_lon_pairs)
            continue
        if resp.status_code in (502, 503, 504):
            delay = min(5 * (attempt + 1), 60)
            logger.warning("fetch_forest_flags_batch HTTP %s, retry in %ds", resp.status_code, delay)
            time.sleep(delay)
            continue
        if resp.status_code != 200:
            logger.warning("fetch_forest_flags_batch HTTP %s → all False", resp.status_code)
            return [False] * len(lat_lon_pairs)

        elements = resp.parsed.get("elements", [])
        break

    if elements is None:
        return [False] * len(lat_lon_pairs)

    # Collect closed polygons from ways (at least 3 nodes)
    polygons = [el["geometry"] for el in elements if len(el.get("geometry", [])) >= 3]
    if not polygons:
        logger.info("fetch_forest_flags_batch: no forest polygons in bbox")
        return [False] * len(lat_lon_pairs)

    flags = [
        any(_point_in_polygon(lat, lon, poly) for poly in polygons)
        for lat, lon in lat_lon_pairs
    ]
    logger.info(
        "fetch_forest_flags_batch: %d polygons, %d/%d points in forest",
        len(polygons), sum(flags), len(lat_lon_pairs),
    )
    return flags


def compute_slopes_for_sampled(all_gpx_points: list, sampled_points: list) -> list:
    """
    Compute the slope angle (degrees) for each point in sampled_points
    from the track elevation profile within a ±500 m window along the path
    (least-squares gradient, robust to GPX elevation noise).

    all_gpx_points — [(lat, lon, elev), ...]
    sampled_points — [(lat, lon, elev, dist_km), ...]
    Returns [slope_deg, ...] in the same order.

    Used as an input to apply_surface_modifiers:
    steep slope → fast drainage → lower effective capacity.
    """
    if not all_gpx_points or not sampled_points:
        return [0.0] * len(sampled_points)

    # Build cumulative distances along the full track
    cum_dists = [0.0]
    for i in range(1, len(all_gpx_points)):
        d = haversine_distance(
            all_gpx_points[i-1][0], all_gpx_points[i-1][1],
            all_gpx_points[i][0],   all_gpx_points[i][1],
        )
        cum_dists.append(cum_dists[-1] + d)

    slopes = []
    for _, _, _, s_dist_km in sampled_points:
        # Collect track points within ±0.5 km of the current position
        window = [
            (cum_dists[i], all_gpx_points[i][2])
            for i in range(len(all_gpx_points))
            if abs(cum_dists[i] - s_dist_km) <= 0.5
            and all_gpx_points[i][2] is not None
            and all_gpx_points[i][2] > 0
        ]

        if len(window) < 2:
            slopes.append(0.0)
            continue

        window.sort()
        elevs = [e for _, e in window]
        dists  = [d for d, _ in window]
        total_dist_km = dists[-1] - dists[0]

        if total_dist_km < 0.01:
            slopes.append(0.0)
            continue

        # Least-squares gradient of elevation over distance. Summing |dz| between
        # neighbouring points (as before) accumulated GPX elevation noise, so even flat
        # roads got several degrees of "slope".
        n = len(dists)
        mx = sum(dists) / n
        my = sum(elevs) / n
        sxx = sum((x - mx) ** 2 for x in dists)
        sxy = sum((x - mx) * (y - my) for x, y in zip(dists, elevs))
        slope_ratio = abs(sxy / sxx) / 1000.0 if sxx > 0 else 0.0   # m per m
        slopes.append(round(math.degrees(math.atan(slope_ratio)), 1))

    return slopes


# Open-Meteo Elevation API (Copernicus DEM GLO-90, no key, up to 100 points per request).
# api.open-elevation.com was used before, but it regularly returned 429 and hung.
# Elevations: OpenTopoData public API, SRTM 30 m. Its limits are per request (100 locations,
# 1 request/s, 1000/day), not per location. The Open-Meteo elevation API counted every
# location against the same quota as the weather (a route took ~2000 of 5000/hour).
ELEVATION_URL = "https://api.opentopodata.org/v1/srtm30m"
ELEVATION_CHUNK = 100
ELEVATION_MIN_INTERVAL_S = 1.1
_elevation_last_call = 0.0
_elevation_lock = threading.Lock()


def _fetch_elevations(locations: list) -> list:
    """Elevations (m, None where unknown) for [(lat, lon), ...], in order."""
    global _elevation_last_call
    out = []
    for i in range(0, len(locations), ELEVATION_CHUNK):
        chunk = locations[i:i + ELEVATION_CHUNK]
        # the 1 request/s limit is per service, not per analysis: hold the lock across
        # the wait and the call
        with _elevation_lock:
            wait = _elevation_last_call + ELEVATION_MIN_INTERVAL_S - time.time()
            if wait > 0:
                time.sleep(wait)
            resp = _http_get_retry(ELEVATION_URL, params={
                "locations": "|".join(f"{la:.6f},{lo:.6f}" for la, lo in chunk),
            }, timeout=30, max_retries=5)
            _elevation_last_call = time.time()
        res = resp.json().get("results") or []
        if len(res) != len(chunk):
            raise Exception(f"elevation: expected {len(chunk)} results, got {len(res)}")
        out.extend(r.get("elevation") for r in res)
    return out


# Topographic position: point elevation minus the mean of a ring around it.
# Negative — a hollow / valley floor that collects water from the slopes; positive — a ridge.
TPI_RING_M = 250.0


def _fetch_terrain_batch_net(lat_lon_pairs: list) -> list:
    """
    Terrain around each point from the 30 m SRTM DEM (see _fetch_elevations):
    7 elevations per point — the centre, +100 m north and east
    (gradient → aspect and terrain slope) and a ring of 4 points at TPI_RING_M (N/E/S/W).

      dz/dy = (elev_N − elev_C) / 100, dz/dx = (elev_E − elev_C) / 100   [m/m]
      aspect        = atan2(−dz/dx, −dz/dy) mod 360   [°, downslope direction]; None if flat
      terrain_slope = degrees(atan(|∇z|))             [°]
      tpi           = elev_C − mean(ring)             [m]

    The longitude offsets are divided by cos(lat), so all offsets are physically the same.
    Returns [{"aspect", "slope", "tpi"} | None, ...]; on an API error — all None
    (neutral factors, does not break the simulation).
    """
    if not lat_lon_pairs:
        return []

    D100 = 100.0 / 111_320.0
    DR = TPI_RING_M / 111_320.0
    locations = []
    for lat, lon in lat_lon_pairs:
        kx = 1.0 / max(0.01, math.cos(math.radians(lat)))
        locations += [
            (lat, lon),
            (lat + D100, lon), (lat, lon + D100 * kx),
            (lat + DR, lon), (lat - DR, lon), (lat, lon + DR * kx), (lat, lon - DR * kx),
        ]
    per = 7

    try:
        elev = _fetch_elevations(locations)
    except Exception as e:
        logger.warning("fetch_terrain_batch: all attempts failed: %s", e)
        return [None] * len(lat_lon_pairs)

    if len(elev) != len(locations):
        logger.warning("fetch_terrain_batch: expected %d results, got %d", len(locations), len(elev))
        return [None] * len(lat_lon_pairs)

    results = []
    for i in range(len(lat_lon_pairs)):
        ec, en, ee, *ring = elev[i * per:(i + 1) * per]
        if ec is None or en is None or ee is None:
            results.append(None)
            continue
        dz_dy = (en - ec) / 100.0
        dz_dx = (ee - ec) / 100.0
        grad = math.hypot(dz_dx, dz_dy)
        ring = [e for e in ring if e is not None]
        results.append({
            "aspect": round(math.degrees(math.atan2(-dz_dx, -dz_dy)) % 360, 1) if grad >= 1e-4 else None,
            "slope":  round(math.degrees(math.atan(grad)), 1),
            "tpi":    round(ec - sum(ring) / len(ring), 1) if len(ring) >= 3 else None,
        })

    n_valid = sum(1 for r in results if r is not None)
    logger.info("fetch_terrain_batch: %d/%d valid", n_valid, len(lat_lon_pairs))
    return results


# ─────────────────────────── Static data cache ────────────────────────────────
# Surface, forest and terrain along a route barely change, while Overpass and
# Open-Elevation are regularly down. Successful responses are stored on disk keyed by a hash of the points.
# The kind names carry a version: bump it when the way the cached values are derived changes.
OSM_CACHE_KIND = "osm3"     # v2: distance to the way line, nearest road wins, tracktype; v3: highway type
TERRAIN_CACHE_KIND = "terrain"
STATIC_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache")
STATIC_CACHE_TTL_DAYS = int(os.getenv("STATIC_CACHE_TTL_DAYS", "30"))


def _static_cache_path(kind: str, lat_lon_pairs: list) -> str:
    raw = ";".join(f"{lat:.5f},{lon:.5f}" for lat, lon in lat_lon_pairs)
    digest = hashlib.sha1(raw.encode()).hexdigest()[:16]
    return os.path.join(STATIC_CACHE_DIR, f"{kind}_{digest}.json")


def _static_cache_get(kind: str, lat_lon_pairs: list, allow_stale: bool = False):
    path = _static_cache_path(kind, lat_lon_pairs)
    try:
        age_days = (time.time() - os.path.getmtime(path)) / 86400
        if age_days > STATIC_CACHE_TTL_DAYS and not allow_stale:
            return None
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _static_cache_put(kind: str, lat_lon_pairs: list, value) -> None:
    try:
        os.makedirs(STATIC_CACHE_DIR, exist_ok=True)
        path = _static_cache_path(kind, lat_lon_pairs)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(value, fh)
        os.replace(tmp, path)
    except OSError as e:
        logger.warning("static cache write failed: %s", e)


def fetch_surface_and_forest_batch(lat_lon_pairs: list):
    """Surfaces, forest canopy and nearest highway type, with a disk cache
    (see _fetch_surface_and_forest_batch_net)."""
    cached = _static_cache_get(OSM_CACHE_KIND, lat_lon_pairs)
    if cached is not None:
        logger.info("fetch_surface_and_forest_batch: cache hit (%d points)", len(lat_lon_pairs))
        return cached["surfaces"], cached["forest"], cached.get("highways") or [None] * len(lat_lon_pairs)

    surfaces, forest, highways = _fetch_surface_and_forest_batch_net(lat_lon_pairs)
    if surfaces and all(s == "error" for s in surfaces):
        # Overpass unavailable — stale data is better than none
        stale = _static_cache_get(OSM_CACHE_KIND, lat_lon_pairs, allow_stale=True)
        if stale is not None:
            logger.warning("fetch_surface_and_forest_batch: Overpass unavailable, using stale cache")
            return stale["surfaces"], stale["forest"], stale.get("highways") or [None] * len(lat_lon_pairs)
    elif surfaces:
        _static_cache_put(OSM_CACHE_KIND, lat_lon_pairs, {"surfaces": surfaces, "forest": forest, "highways": highways})
    return surfaces, forest, highways


def fetch_terrain_batch(lat_lon_pairs: list) -> list:
    """Terrain aspect, slope and TPI with a permanent disk cache (see _fetch_terrain_batch_net)."""
    cached = _static_cache_get(TERRAIN_CACHE_KIND, lat_lon_pairs, allow_stale=True)  # terrain does not change
    if cached is not None:
        logger.info("fetch_terrain_batch: cache hit (%d points)", len(lat_lon_pairs))
        return cached
    try:
        results = _fetch_terrain_batch_net(lat_lon_pairs)
    except Exception as e:  # e.g. a non-JSON response from the service
        logger.warning("fetch_terrain_batch: %s", e)
        return [None] * len(lat_lon_pairs)
    if any(r is not None for r in results):
        _static_cache_put(TERRAIN_CACHE_KIND, lat_lon_pairs, results)
    return results


def fetch_clay_batch(lat_lon_pairs: list) -> list:
    """Clay fraction, % (SoilGrids), with a permanent disk cache: soil does not change.
    On failure — a list of None (the model falls back to default loam)."""
    cached = _static_cache_get("clay", lat_lon_pairs, allow_stale=True)
    if cached is not None:
        return cached
    try:
        from soilgrids import fetch_clay_batch as _net
        clay = _net(lat_lon_pairs)
    except Exception as e:
        logger.warning("fetch_clay_batch: SoilGrids unavailable: %s", e)
        return [None] * len(lat_lon_pairs)
    if any(c is not None for c in clay):
        _static_cache_put("clay", lat_lon_pairs, clay)
    return clay


def aggregate_status(results):
    """Aggregate statuses into percentages"""
    counts = defaultdict(int)
    valid = [r for r in results if "status_key" in r]
    
    for r in valid:
        counts[r["status_key"]] += 1
    
    total = len(valid)
    if total == 0:
        return {}
    
    percentages = {}
    for threshold, label, key in STATUS_THRESHOLDS:
        percentages[key] = {
            "label": label,
            "count": counts[key],
            "percent": counts[key] / total * 100
        }
    
    return percentages


def forecast_trail_drying(results, verbose=True):
    """
    Forecast when the trail will be dry.
    Uses all non-paved points — the same as for the current status.
    """
    valid = [r for r in results if "moisture" in r]
    if not valid:
        return None

    forecast_points = valid
    
    if verbose:
        print(f"\n🔮 Прогноз высыхания по {len(forecast_points)} точкам...")
    
    all_forecasts = []

    # Batch forecast request for all points — one API call instead of N
    lat_lon_pairs = [(p["lat"], p["lon"]) for p in forecast_points]
    try:
        forecasts_data = fetch_forecast_batch(lat_lon_pairs)
    except WeatherLimitError:
        raise
    except Exception as e:
        if verbose:
            print(f"   ⚠️ Ошибка батч-прогноза: {e}")
        forecasts_data = [None] * len(forecast_points)

    for idx, (point, forecast) in enumerate(zip(forecast_points, forecasts_data)):
        if forecast is None:
            if verbose:
                print(f"   [{idx+1}/{len(forecast_points)}] км {point['distance_km']:.0f} ⚠️ нет данных")
            continue
        try:
            initial_state = {
                "moisture":    point["moisture"],
                "capacity":    point["capacity"],
                "wet_index":   point["wet_index"],
                "snow_cover":  point["snow_cover"],
                "stage2_days": point.get("stage2_days", 0),
                "last_date":   point.get("last_date"),
                "frost":       point.get("frost"),
            }
            # The same params as used for the current state —
            # otherwise the forecast "jumps" at the today → tomorrow boundary
            soil_params = point.get("soil_params") or apply_surface_modifiers(
                SOIL_PARAMS,
                point.get("surface", "ground"),
                is_forest=point.get("is_forest", False),
                slope_deg=point.get("slope_deg", 0.0),
                aspect_deg=point.get("aspect_deg"),
                terrain_slope_deg=point.get("terrain_slope_deg"),
                clay_pct=point.get("clay_pct"),
            )
            forecast_results = simulate_forecast(initial_state, forecast, soil_params)
            all_forecasts.append({
                "point": point,
                "forecast": forecast_results,
            })

            if verbose:
                print(f"   [{idx+1}/{len(forecast_points)}] км {point['distance_km']:.0f} ✓")

        except Exception as e:
            if verbose:
                print(f"   [{idx+1}/{len(forecast_points)}] км {point['distance_km']:.0f} ⚠️ {e}")
    
    if not all_forecasts:
        return None
    
    # Group by date
    dates = [f["forecast"][0]["date"] for f in all_forecasts if f["forecast"]]
    if not dates:
        return None
    
    num_days = len(all_forecasts[0]["forecast"])
    daily_stats = []
    
    for day_idx in range(num_days):
        date = all_forecasts[0]["forecast"][day_idx]["date"]
        
        dry_count = 0
        wet_count = 0
        mud_count = 0
        swamp_count = 0
        total_moisture = 0
        total_rain = 0

        for f in all_forecasts:
            if day_idx < len(f["forecast"]):
                m = f["forecast"][day_idx]["moisture"]
                total_moisture += m
                total_rain += f["forecast"][day_idx].get("rain", 0)

                _, status_key = index_status(f["forecast"][day_idx]["index"])
                if status_key == "dry":
                    dry_count += 1
                elif status_key == "wet":
                    wet_count += 1
                elif status_key == "mud":
                    mud_count += 1
                else:
                    swamp_count += 1

        n = len(all_forecasts)
        daily_stats.append({
            "date": date,
            "avg_moisture": total_moisture / n,
            "avg_rain": total_rain / n,
            "dry_pct": dry_count / n * 100,
            "wet_pct": wet_count / n * 100,
            "mud_pct": mud_count / n * 100,
            "swamp_pct": swamp_count / n * 100,
        })
    
    # When 80% becomes "dry" or "wet" (rideable)
    rideable_date = None
    dry_date = None
    
    for ds in daily_stats:
        if rideable_date is None and (ds["dry_pct"] + ds["wet_pct"]) >= 80:
            rideable_date = ds["date"]
        if dry_date is None and ds["dry_pct"] >= 80:
            dry_date = ds["date"]
    
    return {
        "num_points": len(all_forecasts),
        "daily_stats": daily_stats,
        # Per-point state by day:
        # [(point_dict, {date: (status_key, wetness index %, frost phase)}), ...]
        "per_point": [
            (f["point"], {d["date"]: (index_status(d["index"])[1],
                                      round(100 * d["index"]),
                                      d.get("phase"))
                          for d in f["forecast"]})
            for f in all_forecasts
        ],
        "rideable_date": rideable_date,  # 80% dry+wet
        "dry_date": dry_date,             # 80% dry
    }


