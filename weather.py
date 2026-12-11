"""Open-Meteo weather per ~3 km cell: recent days + hourly forecast, daily history for the
model spin-up, rain right now. Temperatures are moved to the elevation of each point."""

import logging
import os
import threading
import time
from collections import OrderedDict, defaultdict
from datetime import datetime, timedelta

from net import WeatherLimitError, http_get_retry, read_json, write_json

logger = logging.getLogger(__name__)


# How many days of weather history to run before the current day (model spin-up).
# In winter evaporation is low, and rain from three weeks ago is still in the ground.
HISTORY_DAYS = 45


# Track points are ~300 m apart, while the Open-Meteo models behind Georgia run on 7–11 km
# grids. Open-Meteo only moves the temperature of the model cell to the elevation of the
# requested coordinate (a fixed lapse rate, see LAPSE_*). Until 2026-12-11 we fetched every
# 0.01° (~1 km) cell to get that per-point temperature, and paid quota mostly for it (~870
# cells for 11 routes). Now: one request per 0.03° (~3 km) cell centre, and the lapse rate
# applied here to each point's own elevation — the same correction, done by us.
# Regression at the switch (11 routes, the same cached weather): mud levels changed on 2
# of 28 days (by one level), road squares on 0 of 49, ride temperature |Δ| 0.2 °C mean,
# 0.9 °C at the 95th percentile. The rest is not elevation: within 3 km the point and the
# centre can fall into different cells of the weather model (a difference that varies
# hour to hour, up to ~4 °C). To return to the old scheme: WEATHER_CELL_DEG = 0.01
# (elevations are then still applied, just with ~1 km fetch cells).
WEATHER_CELL_DEG = 0.03

# Lapse rates Open-Meteo itself applies (measured on 1 119 pairs of neighbouring 0.01°
# cells of its responses, 2026-12-11: the difference is constant in time and proportional
# to the elevation difference): per metre up.
LAPSE_T = -0.0065          # temperature_2m and the daily temperatures
LAPSE_TD = -0.0063         # dew_point_2m
LAPSE_FEELS = -0.0073      # apparent_temperature
# points are grouped into elevation bands inside a cell (0.16 °C per band)
ELEV_BAND_M = 25


def group_by_cell(lat_lon_pairs: list, cell_deg: float = WEATHER_CELL_DEG, elevations=None):
    """Return (a representative of each cell, the cell index for each point).
    The representative is the cell centre (shared by all routes crossing the cell). With
    elevations (metres per point, None — unknown), points of a cell are further split into
    ELEV_BAND_M bands, and the representative is (lat, lon, band elevation): its weather
    from recent_for_cells is moved to that elevation."""
    cells, cell_of, index = [], {}, []
    for n, (lat, lon) in enumerate(lat_lon_pairs):
        ci, cj = round(lat / cell_deg), round(lon / cell_deg)
        ele = elevations[n] if elevations is not None else None
        band = round(ele / ELEV_BAND_M) if ele is not None else None
        key = (ci, cj, band)
        if key not in cell_of:
            cell_of[key] = len(cells)
            centre = (round(ci * cell_deg, 4), round(cj * cell_deg, 4))
            cells.append(centre if band is None else (*centre, band * ELEV_BAND_M))
        index.append(cell_of[key])
    return cells, index


# ── Weather cache ──────────────────────────────────────────────────────────────
# Per ~1 km cell (see group_by_cell) the model needs HISTORY_DAYS of daily weather
# up to today, the forecast for the next days and the precipitation of the next hours.
#
#   history  — days older than RECENT_DAYS: final, stored per cell and never refetched;
#              each day only the missing days are fetched (archive API).
#   recent   — the last RECENT_DAYS, today and FORECAST_DAYS ahead, daily and hourly,
#              in one forecast-API request (past_days/forecast_days).
#              Recent days are still revised by Open-Meteo and the forecast changes.
#              It is fetched only by a route analysis (an explicit refresh), and reused
#              for RECENT_TTL_S so that "refresh all" fetches shared cells once. Everything
#              computed later from a route (ride weather, road day squares) reads the files
#              as they are, of any age: the route's "analysed at" is the weather's age.
#
# Open-Meteo counts every location (and every ~2 weeks of data) as a call; before this,
# each refresh refetched 45 days of history — ~5 calls per cell, now ~1.
RECENT_DAYS = 7
FORECAST_DAYS = 7
RECENT_TTL_S = int(os.getenv("WEATHER_RECENT_TTL_MIN", "15")) * 60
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
#
# Open-Meteo counts a location with more than 10 variables (or more than 2 weeks) as several
# calls. Until 2026-12-11 the recent request had 24 variables (17 hourly + DAILY_VARS); it
# now fetches FETCH_HOURLY_VARS only and derives the rest (_derive), so the files keep the
# full shape for the readers:
#   rain              = precipitation − snowfall·10/7 (water equivalent), showers = 0
#   direct_radiation  = shortwave_radiation − diffuse_radiation
#   surface_pressure  — not fetched: road_wetness computes it from the elevation
#   daily (DAILY_VARS) — from the hourly values of each local day: temperature mean/max/min,
#                       rain_sum, snowfall_sum, wind mean; et0 = sum of hourly et0
# To return to the full request: fetch HOURLY_VARS + "daily": DAILY_VARS in
# recent_for_cells and skip _derive (and bump the file version).
HOURLY_VARS = ["rain", "showers", "snowfall", "precipitation", "temperature_2m",
               "apparent_temperature", "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m",
               "cloud_cover", "precipitation_probability",
               # road wetness (road_wetness.py): drying, dew, snow on the roadside
               "dew_point_2m", "shortwave_radiation", "direct_radiation", "diffuse_radiation",
               "snow_depth", "surface_pressure"]

FETCH_HOURLY_VARS = ["precipitation", "snowfall", "temperature_2m", "apparent_temperature",
                     "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "cloud_cover",
                     "precipitation_probability", "dew_point_2m", "shortwave_radiation",
                     "diffuse_radiation", "snow_depth", "et0_fao_evapotranspiration"]


def _derive(d: dict) -> dict:
    """A reduced recent response (FETCH_HOURLY_VARS) → the full shape (HOURLY_VARS + daily
    DAILY_VARS per local day). Mutates and returns d."""
    H = d.get("hourly") or {}
    times = H.get("time") or []
    n = len(times)
    col = lambda k: H.get(k) or [None] * n
    pr, sn, sw, df = col("precipitation"), col("snowfall"), col("shortwave_radiation"), col("diffuse_radiation")
    H["rain"] = [None if p is None else round(max(0.0, p - (s or 0) * 10 / 7), 2) for p, s in zip(pr, sn)]
    H["showers"] = [None if p is None else 0.0 for p in pr]
    H["direct_radiation"] = [None if a is None or b is None else max(0.0, a - b) for a, b in zip(sw, df)]
    et0 = H.pop("et0_fao_evapotranspiration", None) or [None] * n
    days = OrderedDict()
    for i, t in enumerate(times):
        days.setdefault(t[:10], []).append(i)
    daily = {"time": list(days), **{v: [] for v in DAILY_VARS}}
    for idx in days.values():
        vals = lambda arr: [arr[i] for i in idx if arr[i] is not None]
        T, W_ = vals(col("temperature_2m")), vals(col("wind_speed_10m"))
        daily["temperature_2m_mean"].append(round(sum(T) / len(T), 1) if T else None)
        daily["temperature_2m_max"].append(max(T) if T else None)
        daily["temperature_2m_min"].append(min(T) if T else None)
        daily["rain_sum"].append(round(sum(vals(H["rain"])), 2))
        daily["snowfall_sum"].append(round(sum(vals(sn)), 2))
        daily["et0_fao_evapotranspiration"].append(round(sum(vals(et0)), 2) if vals(et0) else None)
        daily["wind_speed_10m_mean"].append(round(sum(W_) / len(W_), 2) if W_ else None)
    d["daily"] = daily
    return d


def _shift(arr, delta):
    return [None if v is None else round(v + delta, 2) for v in arr] if arr else arr


def at_elevation(d: dict, ele) -> dict:
    """A cell response moved to elevation ele (metres; the response's own elevation is the
    cell centre's): temperatures, dew point and apparent temperature by the LAPSE_* rates.
    A shallow copy: the other arrays are shared with the cached response."""
    base = d.get("elevation")
    if ele is None or base is None or abs(ele - base) < 1:
        return d
    dz = ele - base
    out = {**d, "elevation": ele, "cell_elevation": base}
    if "hourly" in d:
        H = dict(d["hourly"])
        H["temperature_2m"] = _shift(H.get("temperature_2m"), LAPSE_T * dz)
        H["dew_point_2m"] = _shift(H.get("dew_point_2m"), LAPSE_TD * dz)
        H["apparent_temperature"] = _shift(H.get("apparent_temperature"), LAPSE_FEELS * dz)
        out["hourly"] = H
    if "daily" in d:
        D = dict(d["daily"])
        for v in ("temperature_2m_mean", "temperature_2m_max", "temperature_2m_min"):
            D[v] = _shift(D.get(v), LAPSE_T * dz)
        out["daily"] = D
    return out


MAX_LOCATIONS_PER_REQUEST = 50


def _cell_key(lat: float, lon: float) -> str:
    return f"{round(lat / WEATHER_CELL_DEG)}_{round(lon / WEATHER_CELL_DEG)}"


def _om_batch(url: str, cells: list, params: dict) -> list:
    """Open-Meteo request for many locations (chunked); responses in the same order."""
    out = []
    for i in range(0, len(cells), MAX_LOCATIONS_PER_REQUEST):
        chunk = cells[i:i + MAX_LOCATIONS_PER_REQUEST]
        data = http_get_retry(url, params={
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


def _recent_read(path: str, max_age_s):
    """Cached file if younger than max_age_s (any age if None; None otherwise), through the memo."""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    if max_age_s is not None and time.time() - mtime >= max_age_s:
        return None
    with _recent_memo_lock:
        hit = _recent_memo.get(path)
        if hit and hit[0] == mtime:
            _recent_memo.move_to_end(path)
            return hit[1]
    data = read_json(path)
    if data is not None:
        with _recent_memo_lock:
            _recent_memo[path] = (mtime, data)
            while len(_recent_memo) > _RECENT_MEMO_MAX:
                _recent_memo.popitem(last=False)
    return data


def recent_for_cells(cells: list, max_age_s=RECENT_TTL_S) -> list:
    """Recent days + forecast + next hours per cell. Files younger than max_age_s are reused
    (max_age_s None — any cached file; only cells never fetched go to Open-Meteo). When
    Open-Meteo fails, falls back to an older cached file (up to RECENT_STALE_S).
    A cell (lat, lon, elevation) from group_by_cell gets its centre's weather moved to that
    elevation; cells sharing a centre cost one request."""
    centres, slot = [], {}
    for c in cells:
        slot.setdefault((c[0], c[1]), len(centres))
        if len(centres) < len(slot):
            centres.append((c[0], c[1]))
    base = _recent_for_centres(centres, max_age_s)
    return [at_elevation(base[slot[(c[0], c[1])]], c[2] if len(c) > 2 else None) for c in cells]


def _recent_for_centres(cells: list, max_age_s) -> list:
    # version in the name: v2 wind in m/s, v3 full hourly forecast, v4 apparent temperature,
    # v5 cloud cover and precipitation probability, v6 radiation / dew point / snow depth,
    # v7 reduced request + derived variables, 0.03° cell centres
    paths = [os.path.join(WEATHER_DIR, f"recent7_{_cell_key(lat, lon)}.json") for lat, lon in cells]
    out = [_recent_read(p, max_age_s) for p in paths]
    missing = [i for i, d in enumerate(out) if d is None]
    if missing:
        with _recent_fetch_lock:
            # another thread may have fetched them while we waited
            for i in missing:
                out[i] = _recent_read(paths[i], max_age_s)
            missing = [i for i, d in enumerate(out) if d is None]
            if missing:
                try:
                    fresh = [_derive(d) for d in _om_batch(
                        "https://api.open-meteo.com/v1/forecast", [cells[i] for i in missing], {
                            "hourly": ",".join(FETCH_HOURLY_VARS),
                            "past_days": RECENT_DAYS,
                            "forecast_days": FORECAST_DAYS + 1,
                        })]
                except Exception:
                    stale = [_recent_read(paths[i], RECENT_STALE_S) for i in missing]
                    if any(d is None for d in stale):
                        raise
                    logger.warning("weather recent: fetch failed, using cached data up to %d h old",
                                   RECENT_STALE_S // 3600)
                    fresh = stale
                else:
                    for i, d in zip(missing, fresh):
                        write_json(paths[i], d)
                for i, d in zip(missing, fresh):
                    out[i] = d
    logger.info("weather recent: %d cells, %d from cache", len(cells), len(cells) - len(missing))
    return out


def _hist_path(cell) -> str:
    return os.path.join(WEATHER_DIR, f"hist_{HISTORY_SOURCE}_{_cell_key(*cell)}.json")


def _history_for_cells(cells: list, need: list) -> list:
    """Final daily history per cell: {date: {var: value}} covering need[i] = (start, end)
    (inclusive ISO dates). Missing days are fetched from the archive API, grouped by range."""
    hist = [(read_json(_hist_path(c)) or {}) for c in cells]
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
            write_json(_hist_path(cells[i]), hist[i])
            fetched += 1
    logger.info("weather history: %d cells, %d updated in %d requests", len(cells), fetched, len(gaps))
    return hist


def utc_offset_at(lat: float, lon: float) -> int:
    """UTC offset of the local time at a point, seconds (from its Open-Meteo cell)."""
    cells, _ = group_by_cell([(lat, lon)])
    return recent_for_cells(cells)[0].get("utc_offset_seconds", 0)


def cell_today(recent: dict) -> str:
    """Local "today" of a cell: the first day after the RECENT_DAYS past days."""
    return recent["daily"]["time"][RECENT_DAYS]


def _as_daily(rows: list) -> dict:
    """[(date, {var: value}), ...] → Open-Meteo-like {"time": [...], var: [...]}."""
    return {"time": [d for d, _ in rows], **{v: [r.get(v) for _, r in rows] for v in DAILY_VARS}}


def fetch_weather_data_batch(lat_lon_pairs: list, days_back: int = HISTORY_DAYS, elevations=None) -> list:
    """Daily weather for each point from today − days_back to today (inclusive), in the
    Open-Meteo response shape ({"daily": {...}, "utc_offset_seconds"}), at the point's
    elevation when given."""
    cells, index = group_by_cell(lat_lon_pairs, elevations=elevations)
    recent = recent_for_cells(cells)
    spans = []                      # per cell: (first day, last history day)
    for r in recent:
        today = datetime.fromisoformat(cell_today(r)).date()
        spans.append(((today - timedelta(days_back)).isoformat(),
                      (today - timedelta(RECENT_DAYS + 1)).isoformat()))
    need = [(a, b) for a, b in spans if a <= b]
    hist_list = iter(_history_for_cells([c[:2] for c, (a, b) in zip(cells, spans) if a <= b], need)) \
        if need else iter(())
    per_cell = []
    for r, (start, hist_end) in zip(recent, spans):
        h = next(hist_list) if start <= hist_end else {}
        today = cell_today(r)
        rd = r["daily"]
        rows = sorted((d, v) for d, v in h.items() if start <= d <= hist_end)
        rows += [(d, {v: rd[v][k] for v in DAILY_VARS})
                 for k, d in enumerate(rd["time"]) if start <= d <= today]
        daily = _as_daily(rows)
        # the history is the cell centre's: move its days to the cell's elevation too
        # (the recent days in r already are)
        n_hist = sum(1 for d, _ in rows if d <= hist_end)
        dz = r["elevation"] - r["cell_elevation"] if "cell_elevation" in r else 0
        if n_hist and dz:
            for v in ("temperature_2m_mean", "temperature_2m_max", "temperature_2m_min"):
                daily[v] = [None if x is None else round(x + LAPSE_T * dz, 2) if k < n_hist else x
                            for k, x in enumerate(daily[v])]
        per_cell.append({"daily": daily, "utc_offset_seconds": r.get("utc_offset_seconds", 0)})
    return [per_cell[i] for i in index]


def fetch_forecast_batch(lat_lon_pairs: list, days_ahead: int = FORECAST_DAYS, elevations=None) -> list:
    """Daily forecast for each point from today to today + days_ahead (today is included;
    simulate_forecast skips the days already covered by the history), at the point's
    elevation when given."""
    cells, index = group_by_cell(lat_lon_pairs, elevations=elevations)
    per_cell = []
    for r in recent_for_cells(cells):
        today = cell_today(r)
        rd = r["daily"]
        rows = [(d, {v: rd[v][k] for v in DAILY_VARS}) for k, d in enumerate(rd["time"]) if d >= today]
        per_cell.append({"daily": _as_daily(rows[:days_ahead + 1]),
                         "utc_offset_seconds": r.get("utc_offset_seconds", 0)})
    return [per_cell[i] for i in index]


def check_current_rain_batch(lat_lon_pairs: list, threshold_mm: float = 0.3,
                             snow_threshold_cm: float = 0.1) -> tuple:
    """
    Is it precipitating right now or in the next 2 hours (current hour + the next 2).
    Uses the hourly part of the cached recent request (see recent_for_cells). Rain and
    snow are counted separately: snow below freezing does not soak the ground.
    Returns (is_raining, rain_mm, is_snowing, snow_cm) — averages over cells for 3 hours.
    """
    if not lat_lon_pairs:
        return False, 0.0, False, 0.0
    cells, _ = group_by_cell(lat_lon_pairs)
    try:
        data = recent_for_cells(cells)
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
