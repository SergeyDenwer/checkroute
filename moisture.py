"""Soil moisture model of the surface layer along a route.

Daily simulation per unpaved checkpoint (rain, snow and melt, evaporation, drainage,
frost) with surface / forest / slope / clay / relief modifiers → wetness index → status
today and for the days ahead."""

import logging
import math
from collections import defaultdict

from net import WeatherLimitError
from weather import fetch_forecast_batch

logger = logging.getLogger(__name__)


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


def forecast_trail_drying(results):
    """Per-day forecast of the unpaved points (the same as for the current status):
    {"daily_stats": [{date, avg_rain, dry/wet/mud/swamp_pct, ...}], "per_point": [...]}."""
    forecast_points = [r for r in results if "moisture" in r]
    if not forecast_points:
        return None
    all_forecasts = []

    # Batch forecast request for all points — one API call instead of N
    lat_lon_pairs = [(p["lat"], p["lon"]) for p in forecast_points]
    try:
        forecasts_data = fetch_forecast_batch(lat_lon_pairs,
                                              elevations=[p.get("elevation") for p in forecast_points])
    except WeatherLimitError:
        raise
    except Exception as e:
        logger.warning("forecast batch failed: %r", e)
        return None

    for point, forecast in zip(forecast_points, forecasts_data):
        if forecast is None:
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
            forecast_results = simulate_forecast(initial_state, forecast, point["soil_params"])
            all_forecasts.append({"point": point, "forecast": forecast_results})
        except Exception:
            logger.exception("forecast of the point at km %.1f failed", point["distance_km"])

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
    
    return {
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
    }
