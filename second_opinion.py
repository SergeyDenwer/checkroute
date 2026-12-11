"""Second opinion: Open-Meteo's own soil-moisture model on a ~10 km grid, compared with
ours on a common scale — "wetter than X% of the last 45 days"."""

import logging
from collections import defaultdict
from datetime import datetime, timedelta

from net import WeatherLimitError, http_get_retry
from weather import HISTORY_DAYS, group_by_cell

logger = logging.getLogger(__name__)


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
    cells, index = group_by_cell(lat_lon_pairs, SOIL_REF_CELL_DEG)
    params = {
        "latitude": ",".join(str(lat) for lat, lon in cells),
        "longitude": ",".join(str(lon) for lat, lon in cells),
        "hourly": "soil_moisture_1_to_3cm,soil_temperature_6cm",
        "past_days": days_back,
        "forecast_days": days_ahead,
        "temporal_resolution": "hourly_6",
        "timezone": "auto",
    }
    data = http_get_retry("https://api.open-meteo.com/v1/forecast", params=params,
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
