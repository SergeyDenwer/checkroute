"""Water on the asphalt along the ride: an hourly "bucket" per point.

Prototype. The physics follows the open road weather models (FMI RoadSurf, MIT; METRo,
Environment Canada — equations only), with thresholds that are estimates, not measurements
(no one has measured when a bicycle tyre starts to spray). Research notes:
reports/Прогноз мокрого асфальта.md (not in git).

Per point and hour (Open-Meteo hourly values describe the preceding hour):
  W  — liquid water on the surface, mm (texture + pores hold ~1 mm, the rest runs off)
  S  — snow / slush on the road, mm water equivalent
  + rain (liquid part of precipitation)
  + snow that falls on a road warmer than ~0.5 °C melts at once
  meltwater from the roadside snowpack (snow_depth of the cell) is a separate flag: streams
    across the road, more on a hillside or in a hollow — "wet in places", not a film
  − evaporation: Penman (open water) with the energy at the road — sun after terrain and
    forest shading, sky longwave — scaled by the wet fraction min(1, W / 0.5) (METRo)
  − traffic: cars throw water off the wheel tracks; the rider's edge of the road dries less,
    so half of RoadSurf's rate, and only on busy roads (OSM highway type)
  + dew when the evaporation turns negative on calm nights (only up to "damp")
  Ice: water on a road whose surface is estimated below 0 °C.

The coefficients marked TUNE are guesses to check against what riders actually see.
"""

import math
from datetime import datetime, timedelta

from trail_moisture_v4 import PAVED_SURFACES

# ── Constants ────────────────────────────────────────────────────────────────

W_MAX = 1.0            # mm the surface holds; the rest runs off within the hour (RoadSurf 1+1, METRo 0.2)
WET_FRACTION_MM = 0.5  # below this the surface is only partly wet (METRo, after Sass 1992)
RAIN_MIN = 0.05        # mm/h, less is ignored (RoadSurf)
DEW_MAX = 0.06         # mm/h, measured dew rarely exceeds this
ALBEDO = 0.1           # asphalt
SNOW_ALBEDO_ROAD = 0.5   # dirty slush on the road
SNOW_ALBEDO_SIDE = 0.7   # roadside snowpack
LF = 334e3             # J/kg, latent heat of fusion
LV = 2.45e6            # J/kg, latent heat of vaporisation
SIGMA = 5.67e-8
SPINUP_H = 48          # hours simulated before the ride starts

# Classes at arrival time (mm of free water) — estimates, see the report
DAMP_MM = 0.1
WET_MM = 0.3           # a steady stripe up the back without mudguards
WATER_MM = 0.8
RAINING_MMH = 0.2

# Traffic by OSM highway type → share of the water removed per hour at the rider's edge.
# RoadSurf uses 0.145/h for an average Finnish road; the edge gets about half. TUNE
TRAFFIC = {
    "motorway": 0.07, "motorway_link": 0.05, "trunk": 0.07, "trunk_link": 0.05,
    "primary": 0.06, "primary_link": 0.04, "secondary": 0.035, "secondary_link": 0.03,
}
# Snow ploughed off the road per hour by road type. TUNE
PLOUGH = {"motorway": 0.5, "trunk": 0.5, "primary": 0.4, "secondary": 0.3, "tertiary": 0.15}

POP_FULL = 30          # %: precipitation counts in full from this probability on


def rain_confidence(pop) -> float:
    """Weight of the forecast precipitation by its probability (1 when unknown)."""
    return 1.0 if pop is None else max(0.0, min(1.0, pop / POP_FULL))


def is_paved(surface) -> bool:
    """Surfaces come normalised by the model (chipseal → asphalt, paving stones → sett …)."""
    return surface in PAVED_SURFACES


# ── Sun ──────────────────────────────────────────────────────────────────────

def sun_position(t_utc: datetime, lat: float, lon: float):
    """Solar elevation and azimuth (degrees, azimuth clockwise from north)."""
    n = t_utc.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1 + (t_utc.hour - 12) / 24)
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    eot = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))   # minutes
    minutes = t_utc.hour * 60 + t_utc.minute + eot + 4 * lon
    ha = math.radians(minutes / 4 - 180)
    phi = math.radians(lat)
    sin_el = math.sin(phi) * math.sin(decl) + math.cos(phi) * math.cos(decl) * math.cos(ha)
    el = math.asin(max(-1.0, min(1.0, sin_el)))
    az = math.atan2(math.sin(ha), math.cos(ha) * math.sin(phi) - math.tan(decl) * math.cos(phi))
    return math.degrees(el), (math.degrees(az) + 180) % 360


def _sunlit(el: float, az: float, site: dict) -> bool:
    """Direct sun reaches the road: not blocked by the slope above it. On a hillside the
    terrain rises in the direction opposite to the aspect; the horizon there is about the
    terrain slope (plus a few degrees in a hollow)."""
    if el <= 0:
        return False
    horizon = 2.0 + (4.0 if site["hollow"] else 0.0)
    if site["aspect"] is not None and site["tslope"]:
        uphill = (site["aspect"] + 180) % 360
        facing = math.cos(math.radians(az - uphill))      # 1 — the sun is straight over the slope
        if facing > 0:
            horizon += site["tslope"] * facing
    return el > horizon


# ── Physics helpers ──────────────────────────────────────────────────────────

def _es(t):
    """Saturation vapour pressure, kPa (Tetens)."""
    return 0.6108 * math.exp(17.27 * t / (t + 237.3))


def _penman_mmh(ta, td, u10, cloud, rs_road, pressure_kpa, sky_open):
    """Evaporation (+) or condensation (−) from a wet asphalt surface, mm/h."""
    es, ea = _es(ta), _es(min(td, ta))
    delta = 4098 * es / (ta + 237.3) ** 2
    gamma = 0.000665 * pressure_kpa
    tk = ta + 273.15
    # sky longwave: Brutsaert clear sky, more under clouds; trees / slopes radiate as at air temp
    eps_clear = 1.24 * (ea * 10 / tk) ** (1 / 7)
    eps = min(1.0, eps_clear * (1 + 0.22 * (cloud / 100) ** 2))
    eps = sky_open * eps + (1 - sky_open)
    l_net = (eps - 0.95) * SIGMA * tk ** 4          # wet surface at about air temperature
    rn = (1 - ALBEDO) * rs_road + l_net
    # the road stores heat: by day part of the energy goes into it, at night it gives it back
    avail = 0.7 * rn if rn > 0 else 0.5 * rn
    u2 = max(0.5, u10 * 0.75)
    ra = 208 / u2                                    # s/m, FAO open-air resistance. TUNE (RoadSurf ~30)
    rho_cp = 1.2 * pressure_kpa / 101.3 * 1013
    le = (delta * avail + rho_cp * (es - ea) / ra) / (delta + gamma)
    return le / LV * 3600


def _surface_temp(ta, rs_road, cloud, u10, sun_up):
    """Rough road surface temperature: warmer than air in the sun, colder on clear calm nights."""
    if sun_up:
        return ta + 0.012 * rs_road
    calm = 1.0 if u10 < 3 else 0.5
    return ta - 3.0 * (1 - cloud / 100) * calm


# ── Bucket ───────────────────────────────────────────────────────────────────

def _site(point: dict) -> dict:
    tpi = point.get("tpi")
    return {
        "forest": bool(point.get("forest")),
        "aspect": point.get("aspect"),
        "tslope": point.get("tslope") or 0.0,
        "hollow": (tpi is not None and tpi < -3) or point.get("relief") == "hollow",
        "traffic": TRAFFIC.get(point.get("hw"), 0.0),
        "plough": PLOUGH.get((point.get("hw") or "").replace("_link", ""), 0.05),
    }


def _site_key(site: dict):
    asp = None if site["aspect"] is None else round(site["aspect"] / 30) * 30
    return (site["forest"], asp, round(site["tslope"] / 3) * 3, site["hollow"], site["traffic"], site["plough"])


def simulate(hourly: dict, i0: int, i1: int, lat: float, lon: float, utc_offset_s: int,
             elevation_m: float, site: dict, sun: dict = None) -> list:
    """Run the bucket over hours i0..i1 (inclusive) of an Open-Meteo hourly block.
    Returns per hour: {"w", "s", "ice", "melt", "rain"} at the end of that hour.
    sun — cache of the sun position per hour index, shared by the sites of one cell."""
    H = hourly
    sun = {} if sun is None else sun

    def get(k, i, d=0.0):
        arr = H.get(k)
        v = arr[i] if arr and i < len(arr) else None
        return d if v is None else v

    p_default = 101.3 * ((293 - 0.0065 * (elevation_m or 0)) / 293) ** 5.26
    sky_open = 0.55 if site["forest"] else 0.85 if site["hollow"] else 0.95
    w = s = 0.0
    out = []
    for i in range(i0, i1 + 1):
        if i not in sun:
            t_mid = datetime.fromisoformat(H["time"][i]) - timedelta(minutes=30, seconds=utc_offset_s)
            sun[i] = sun_position(t_mid, lat, lon)
        el, az = sun[i]
        ta = get("temperature_2m", i)
        td = get("dew_point_2m", i, ta - 3)
        u10 = get("wind_speed_10m", i)
        cloud = get("cloud_cover", i, 50)
        pres = get("surface_pressure", i, p_default * 10) / 10
        direct, diffuse = get("direct_radiation", i), get("diffuse_radiation", i)
        if not direct and not diffuse:
            diffuse = get("shortwave_radiation", i)
        lit = _sunlit(el, az, site)
        rs_road = (direct * (1.0 if lit else 0.0) * (0.3 if site["forest"] else 1.0)
                   + diffuse * (0.6 if site["forest"] else 1.0) * sky_open)
        ts = _surface_temp(ta, rs_road, cloud, u10, el > 0)

        # far-ahead hours: the deterministic model may rain where the ensemble says 0–5 %,
        # so precipitation is weighted by its probability below POP_FULL
        conf = rain_confidence(get("precipitation_probability", i, None))
        precip = get("precipitation", i) * conf
        liquid = (get("rain", i) + get("showers", i)) * conf
        snow_we = max(0.0, precip - liquid)
        raining = liquid >= RAIN_MIN
        if raining:
            w += liquid
        if snow_we >= RAIN_MIN:
            if ts > 0.5:
                w += snow_we              # melts on a warm road
            else:
                s += snow_we
        # snow / slush on the road: melts with warmth and sun, gets ploughed off
        if s > 0:
            if ta > 0 or ts > 0:
                m = 0.2 * max(ta, 0) + (1 - SNOW_ALBEDO_ROAD) * rs_road / LF * 3600
                m = min(s, m)
                s -= m
                w += m
            s -= s * site["plough"]
            if s < 0.05:
                s = 0.0
        # roadside snow melting onto the road
        melt_in = 0.0
        depth = get("snow_depth", i)
        if depth > 0.03 and (ta > 0 or rs_road > 150):
            rs_open = direct + diffuse
            side = 0.15 * max(ta, 0) + (1 - SNOW_ALBEDO_SIDE) * rs_open / LF * 3600
            share = min(0.3, 0.03 + 0.01 * site["tslope"] + (0.1 if site["hollow"] else 0.0))   # TUNE
            # streams across the road, not a film: a flag of its own ("местами мокро")
            melt_in = side * share
        w = min(w, W_MAX)
        # evaporation / dew; none on a frozen surface (RoadSurf: below 0.25 °C)
        if ts > 0.25:
            e = _penman_mmh(ta, td, u10, cloud, rs_road, pres, sky_open)
            if e > 0:
                w -= min(w, e * min(1.0, w / WET_FRACTION_MM))
            elif u10 < 4 and ts <= td + 1.5 and w < WET_MM:
                # dew makes the road damp, not wet (0.1–0.3 mm a night measured)
                w = min(WET_MM - 0.01, w + min(-e, DEW_MAX))
        # traffic at the rider's edge
        if w > DAMP_MM and site["traffic"]:
            w -= min(w - DAMP_MM, max(site["traffic"] * w, site["traffic"] * 0.4))
        w = max(0.0, min(w, W_MAX))
        out.append({"w": w, "s": s, "ice": w >= DAMP_MM and ts <= 0, "melt": melt_in >= 0.03,
                    "rain": liquid >= RAINING_MMH})
    return out


def classify(w: float, s: float, ice: bool, melt: bool, rain: bool) -> str:
    if rain:
        return "rain"
    if s >= 0.3:
        return "snow"
    if ice:
        return "ice"
    if w >= WATER_MM:
        return "water"
    if w >= WET_MM:
        return "wet"
    if melt:
        return "melt"
    if w >= DAMP_MM:
        return "damp"
    return "dry"


WET_CLASSES = {"rain", "water", "wet"}


def road_along(points: list, cell_index: list, recent: list, arrivals: list, cache: dict = None) -> list:
    """Road state at the arrival time of each point (None for unpaved / unknown points).
    recent — Open-Meteo responses per cell, arrivals — local datetime per point (or None).
    cache — a dict kept across calls with the same weather (several dates of one route):
    then each site is simulated once over the whole hourly block."""
    full = cache is not None
    cache = {} if cache is None else cache
    sims = cache.setdefault("sims", {})
    suns = cache.setdefault("sun", {})
    first_last = {}
    for a, c in zip(arrivals, cell_index):
        if a is not None:
            f, l = first_last.get(c, (a, a))
            first_last[c] = (min(f, a), max(l, a))
    out = []
    for p, ci, t in zip(points, cell_index, arrivals):
        if t is None or not is_paved(p.get("surface")):
            out.append(None)
            continue
        r = recent[ci]
        H = r["hourly"]
        times = H["time"]
        site = _site(p)
        key = (ci, _site_key(site))
        if key not in sims:
            if full:
                i0, i1 = 0, len(times) - 1        # the whole block: past days are the spin-up
            else:
                # from SPINUP_H before the first arrival in this cell to 24 h after the last
                first, last = first_last[ci]
                start = (first - timedelta(hours=SPINUP_H)).strftime("%Y-%m-%dT%H:00")
                end = (last + timedelta(hours=25)).strftime("%Y-%m-%dT%H:00")
                i0 = next((k for k, tt in enumerate(times) if tt >= start), 0)
                i1 = max(i0, next((k for k, tt in enumerate(times) if tt >= end), len(times) - 1))
            sims[key] = (i0, simulate(H, i0, i1, r["latitude"], r["longitude"],
                                      r.get("utc_offset_seconds", 0), r.get("elevation", 0), site,
                                      suns.setdefault(ci, {})))
        i0, sim = sims[key]
        # the hour that contains the arrival: values at its end
        h_end = (t.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1 if t.minute or t.second else 0))
        try:
            k = times.index(h_end.strftime("%Y-%m-%dT%H:00")) - i0
        except ValueError:
            out.append(None)
            continue
        if not 0 <= k < len(sim):
            out.append(None)
            continue
        st = sim[k]
        cls = classify(st["w"], st["s"], st["ice"], st["melt"], st["rain"])
        row = {"cls": cls, "w": round(st["w"], 2)}
        if cls in WET_CLASSES:
            # first hour after arrival when the edge of the road is below the "wet" threshold
            for j in range(k + 1, len(sim)):
                if not sim[j]["rain"] and sim[j]["w"] < WET_MM:
                    row["dry_at"] = h_end + timedelta(hours=j - k)   # datetime: compare across midnight
                    break
        out.append(row)
    return out
