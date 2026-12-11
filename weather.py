"""Open-Meteo weather per ~1 km cell: recent days + hourly forecast (cached for an hour),
daily history for the model spin-up, rain right now."""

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


# Track points are ~300 m apart, while Open-Meteo models compute precipitation on
# 7–11 km cells. Temperature is adjusted for the elevation of each coordinate, so we group
# no coarser than ~1 km (0.01°): precipitation is not lost, terrain effects on temperature are kept,
# and there are ~3x fewer requests (and less Open-Meteo quota used).
WEATHER_CELL_DEG = 0.01


def group_by_cell(lat_lon_pairs: list, cell_deg: float = WEATHER_CELL_DEG):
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
HOURLY_VARS = ["rain", "showers", "snowfall", "precipitation", "temperature_2m",
               "apparent_temperature", "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m",
               "cloud_cover", "precipitation_probability",
               # road wetness (road_wetness.py): drying, dew, snow on the roadside
               "dew_point_2m", "shortwave_radiation", "direct_radiation", "diffuse_radiation",
               "snow_depth", "surface_pressure"]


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
    Open-Meteo fails, falls back to an older cached file (up to RECENT_STALE_S)."""
    # version in the name: v2 wind in m/s, v3 full hourly forecast, v4 apparent temperature,
    # v5 cloud cover and precipitation probability, v6 radiation / dew point / snow depth
    paths = [os.path.join(WEATHER_DIR, f"recent6_{_cell_key(lat, lon)}.json") for lat, lon in cells]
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


def fetch_weather_data_batch(lat_lon_pairs: list, days_back: int = HISTORY_DAYS) -> list:
    """Daily weather for each point from today − days_back to today (inclusive), in the
    Open-Meteo response shape ({"daily": {...}, "utc_offset_seconds"})."""
    cells, index = group_by_cell(lat_lon_pairs)
    recent = recent_for_cells(cells)
    spans = []                      # per cell: (first day, last history day)
    for r in recent:
        today = datetime.fromisoformat(cell_today(r)).date()
        spans.append(((today - timedelta(days_back)).isoformat(),
                      (today - timedelta(RECENT_DAYS + 1)).isoformat()))
    need = [(a, b) for a, b in spans if a <= b]
    hist_list = iter(_history_for_cells([c for c, (a, b) in zip(cells, spans) if a <= b], need)) \
        if need else iter(())
    per_cell = []
    for r, (start, hist_end) in zip(recent, spans):
        h = next(hist_list) if start <= hist_end else {}
        today = cell_today(r)
        rd = r["daily"]
        rows = sorted((d, v) for d, v in h.items() if start <= d <= hist_end)
        rows += [(d, {v: rd[v][k] for v in DAILY_VARS})
                 for k, d in enumerate(rd["time"]) if start <= d <= today]
        per_cell.append({"daily": _as_daily(rows), "utc_offset_seconds": r.get("utc_offset_seconds", 0)})
    return [per_cell[i] for i in index]


def fetch_forecast_batch(lat_lon_pairs: list, days_ahead: int = FORECAST_DAYS) -> list:
    """Daily forecast for each point from today to today + days_ahead (today is included;
    simulate_forecast skips the days already covered by the history)."""
    cells, index = group_by_cell(lat_lon_pairs)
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
