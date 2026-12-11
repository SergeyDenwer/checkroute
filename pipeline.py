"""
Route computation: GPX → per-point ground state for today and the next 6 days.

analyze_gpx(path, progress, name) → (RouteCardData, None) | (None, error text)
progress — async callback (stage text, fraction 0…1) for the status shown in the app.
"""

import asyncio
import logging
import os
import threading
from datetime import datetime, timedelta

from route_result import (
    RouteCardData, ForecastRow, RouteMapData, MapDay,
    compute_condition_index, verdict_from_ci,
)

import analysis_store
import route_library

# Import the logic from v4
from trail_moisture_v4 import (
    parse_gpx,
    sample_points_by_distance,
    fetch_surface_and_forest_batch,
    fetch_weather_data_batch,
    fetch_terrain_batch,
    fetch_clay_batch,
    soil_second_opinion,
    fetch_soil_reference_for,
    our_relative,
    om_relative,
    compute_slopes_for_sampled,
    apply_surface_modifiers,
    simulate_moisture,
    aggregate_status,
    adaptive_sample_km,
    forecast_trail_drying,
    check_current_rain_batch,
    haversine_distance,
    SOIL_PARAMS,
    PAVED_SURFACES,
    HISTORY_DAYS,
    WeatherLimitError,
)


logger = logging.getLogger("checkroute.pipeline")

# An analysis of a route from "my routes" newer than this is considered valid
REUSE_MIN = int(os.getenv("BATCH_REUSE_MIN", "120"))

VERDICT_LABELS = {
    0: "ДОЖДЬ",
    1: "НЕЛЬЗЯ",
    2: "СКОРЕЕ НЕЛЬЗЯ",
    3: "СКОРЕЕ МОЖНО",
    4: "МОЖНО",
}

# Precipitation threshold for the RAIN (ДОЖДЬ) status in the forecast (mm, mean over route points)
RAIN_DAY_MM = float(os.getenv("RAIN_DAY_MM", "3"))



async def _no_progress(text: str, frac: float = None):
    pass


DAYS_RU = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
VERDICT_EMOJI = {4: "✅", 3: "🟢", 2: "🟠", 1: "🔴", 0: "🌧"}


def _day_level(ds: dict) -> int:
    """Verdict for a forecast day: 0 = rain, 1…4 by the mud share of unpaved distance."""
    if ds.get("avg_rain", 0) >= RAIN_DAY_MM:
        return 0
    ci = compute_condition_index(ds["dry_pct"], ds["wet_pct"], ds["mud_pct"], ds["swamp_pct"])
    return verdict_from_ci(ci)[1]


def _day_label(day, today) -> str:
    delta = (day - today).days
    if delta == 0:
        return "сегодня"
    if delta == 1:
        return "завтра"
    return f"{DAYS_RU[day.weekday()]} {day.strftime('%d.%m')}"


async def analyze_gpx(gpx_path: str, progress=None, route_name: str = ""):
    """
    Analyze a GPX.
    Returns (RouteCardData, None) on success or (None, error_text) on failure.
    """
    try:
        return await _analyze_gpx(gpx_path, progress or _no_progress, route_name)
    except WeatherLimitError as e:
        return None, e.user_message()


# One heavy analysis at a time across all jobs (OSM / DEM / weather payloads and the gpx
# tree add up to hundreds of MB; the droplet has 1 GB and no swap)
_heavy = threading.Semaphore(int(os.getenv("HEAVY_ANALYSES", "1")))


async def _analyze_gpx(gpx_path: str, progress, route_name: str = ""):
    if not _heavy.acquire(blocking=False):
        await progress("Жду, пока посчитается другой маршрут", 0.0)
        await asyncio.to_thread(_heavy.acquire)
    try:
        return await _analyze_gpx_now(gpx_path, progress, route_name)
    finally:
        _heavy.release()


async def _analyze_gpx_now(gpx_path: str, progress, route_name: str = ""):
    points = parse_gpx(gpx_path)
    if not points:
        return None, "❌ GPX файл пустой или повреждён"

    total_distance = sum(
        haversine_distance(points[i-1][0], points[i-1][1], points[i][0], points[i][1])
        for i in range(1, len(points))
    )

    sampled = sample_points_by_distance(points, adaptive_sample_km(total_distance))

    # Slope for each point from the GPX elevation profile (zero API requests)
    slope_degs = compute_slopes_for_sampled(points, sampled)

    total = len(sampled)
    await progress(f"Анализирую {total} контрольных точек", 0.05)

    # Surface icons for the live log
    _SURFACE_ICONS = {
        "asphalt": "🛣", "paved": "🛣", "concrete": "🛣",
        "gravel": "🪨", "fine_gravel": "🪨", "compacted": "🪨",
        "ground": "🌱", "dirt": "🌱", "unpaved": "🌱", "grass": "🌿",
        "sand": "🏖", "mud": "💧", "rock": "⛰",
    }

    def _surface_icon(s: str) -> str:
        return _SURFACE_ICONS.get(s, "❓")

    results = []
    errors = 0
    skipped_paved = 0
    # Status of each checkpoint for the map (including asphalt and skipped ones)
    point_status = ["nodata"] * len(sampled)

    lat_lon_pairs = [(lat, lon) for lat, lon, elev, dist_km in sampled]

    # Phase 1a: surfaces + forest canopy — one Overpass request instead of two
    await progress("Покрытие и лес по OSM", 0.15)
    surfaces, forest_flags, highways = await asyncio.to_thread(fetch_surface_and_forest_batch, lat_lon_pairs)

    # Phase 1b: terrain around each point from the DEM: aspect, slope, hollows / ridges
    await progress("Склоны по рельефу", 0.35)
    terrain = await asyncio.to_thread(fetch_terrain_batch, lat_lon_pairs)
    clay_pcts = await asyncio.to_thread(fetch_clay_batch, lat_lon_pairs)

    # Phase 2: weather for unpaved points only (one Open-Meteo request)
    unpaved_indices = [
        i for i, s in enumerate(surfaces)
        if s not in PAVED_SURFACES and s != "error"
    ]
    unpaved_pairs = [lat_lon_pairs[i] for i in unpaved_indices]

    weather_by_index: dict = {}
    rain_now = snow_now = False
    rain_now_mm = 0.0
    if unpaved_pairs:
        await progress(f"Погода для {len(unpaved_pairs)} грунтовых точек", 0.5)
        try:
            weather_batch = await asyncio.to_thread(
                fetch_weather_data_batch, unpaved_pairs, HISTORY_DAYS
            )
            for list_pos, orig_idx in enumerate(unpaved_indices):
                weather_by_index[orig_idx] = weather_batch[list_pos]
        except WeatherLimitError:
            raise
        except Exception as e:
            logger.warning("Weather batch error: %s", e)
        try:
            rain_now, rain_now_mm, snow_now, _ = await asyncio.to_thread(
                check_current_rain_batch, unpaved_pairs
            )
        except WeatherLimitError:
            raise
        except Exception as e:
            logger.warning("Rain check error: %s", e)

    # Point data for tooltips in the Mini App
    point_info = [{"surface": surfaces[i] if i < len(surfaces) else "error",
                   "forest": bool(forest_flags[i]) if i < len(forest_flags) else False,
                   "slope": round(slope_degs[i], 1) if i < len(slope_degs) else 0.0}
                  for i in range(len(sampled))]
    # for the road wetness along the ride: traffic (road type) and terrain shading
    for i, info in enumerate(point_info):
        if i < len(highways) and highways[i]:
            info["hw"] = highways[i]
        dem = (terrain[i] if i < len(terrain) else None) or {}
        if dem.get("aspect") is not None and dem.get("slope") is not None:
            info["aspect"] = round(dem["aspect"])
            info["tslope"] = round(dem["slope"], 1)
        if dem.get("tpi") is not None:
            info["tpi"] = round(dem["tpi"], 1)   # < 0 — hollow (more shade, meltwater)

    # Phase 3: simulation (pure computation)
    await progress("Считаю влажность", 0.8)
    progress_lines: list[str] = []

    for idx, (lat, lon, elev, dist_km) in enumerate(sampled):
        surface   = surfaces[idx]
        is_forest = forest_flags[idx] if idx < len(forest_flags) else False
        slope_deg = slope_degs[idx]   if idx < len(slope_degs)   else 0.0
        _dem      = (terrain[idx] if idx < len(terrain) else None) or {}
        aspect_deg, terrain_slope_deg, tpi_m = _dem.get("aspect"), _dem.get("slope"), _dem.get("tpi")
        try:
            if surface == "error":
                skipped_paved += 1
                progress_lines.append(f"  км {dist_km:.1f} — ⚠️ нет данных OSM")
                continue
            if surface in PAVED_SURFACES:
                skipped_paved += 1
                point_status[idx] = "paved"
                progress_lines.append(f"  км {dist_km:.1f} — {_surface_icon(surface)} {surface} (пропущено)")
                continue

            weather = weather_by_index.get(idx)
            if weather is None:
                errors += 1
                progress_lines.append(f"  км {dist_km:.1f} — ❌ нет данных погоды")
                continue

            point_soil = apply_surface_modifiers(SOIL_PARAMS, surface,
                                                 is_forest=is_forest,
                                                 slope_deg=slope_deg,
                                                 aspect_deg=aspect_deg,
                                                 terrain_slope_deg=terrain_slope_deg,
                                                 clay_pct=clay_pcts[idx] if idx < len(clay_pcts) else None,
                                                 tpi_m=tpi_m)
            state = simulate_moisture(weather, point_soil)
            status_label, status_key = state["status_label"], state["status_key"]
            logger.info(
                "point km=%.1f surface=%s forest=%s slope=%.1f° aspect=%s "
                "cap=%.2f desorpt=%.2f eto_f=%.2f ddf=%.1f clay=%.0f%% relief=%+.2f "
                "moisture=%.2f capacity=%.2f idx=%.2f frost=%s snow_cover=%.1f → %s",
                dist_km, surface, is_forest, slope_deg,
                f"{aspect_deg:.0f}°" if aspect_deg is not None else "flat",
                point_soil["capacity"], point_soil["desorptivity"],
                point_soil["eto_factor"], point_soil["degree_day_factor"], point_soil["clay_pct"],
                point_soil["relief_w"],
                state["moisture"], state["capacity"], state["index"], state["phase"],
                state["snow_cover"],
                status_key,
            )
            results.append({
                "lat": lat, "lon": lon, "elevation": elev,
                "distance_km": dist_km,
                "idx":         idx,
                "moisture":    state["moisture"],
                "capacity":    state["capacity"],
                "wet_index":   state["wet_index"],
                "snow_cover":  state["snow_cover"],
                "stage2_days": state["stage2_days"],
                "last_date":   state["last_date"],
                "frost":       state["frost"],
                "index":       state["index"],
                "phase":       state["phase"],
                "index_history": state["index_history"],
                "clay_pct":    point_soil["clay_pct"] if point_soil["clay_known"] else None,
                "soil_params": point_soil,
                "surface":     surface,
                "is_forest":   is_forest,
                "slope_deg":   slope_deg,
                "aspect_deg":  aspect_deg,
                "status_label": status_label,
                "status_key":   status_key,
            })
            point_status[idx] = status_key
            point_info[idx]["moisture_pct"] = round(100 * state["index"])
            if point_soil["clay_known"]:
                point_info[idx]["clay"] = round(point_soil["clay_pct"])
            if point_soil["relief_w"] >= 0.4:
                point_info[idx]["relief"] = "hollow"
            elif point_soil["relief_w"] <= -0.4:
                point_info[idx]["relief"] = "ridge"
            progress_lines.append(f"  км {dist_km:.1f} — {_surface_icon(surface)} {surface} → {status_label}")
        except Exception as e:
            errors += 1
            logger.warning(f"Point {idx} error: {e}")
            progress_lines.append(f"  км {dist_km:.1f} — ❌ ошибка")

    # all asphalt (no unpaved point at all): nothing to simulate, but the route is still
    # worth saving — the road tab only needs the weather along the ride
    all_paved = not results and not unpaved_pairs and "paved" in point_status
    if not results and not all_paved:
        return None, "❌ Не удалось получить данные погоды ни для одной точки"

    agg = aggregate_status(results)
    dry_pct   = agg.get("dry",   {}).get("percent", 0)
    wet_pct   = agg.get("wet",   {}).get("percent", 0)
    mud_pct   = agg.get("mud",   {}).get("percent", 0)
    swamp_pct = agg.get("swamp", {}).get("percent", 0)

    ci = compute_condition_index(dry_pct, wet_pct, mud_pct, swamp_pct)
    _, verdict_level = verdict_from_ci(ci)

    # If it is raining now or within the next 2 hours, the verdict is RAIN (ДОЖДЬ)
    if rain_now:
        verdict_level = 0
        logger.info("Rain now detected (%.2f mm/3h) — overriding verdict to ДОЖДЬ", rain_now_mm)

    # Build forecast rows — 7 days in chronological order,
    # and each point's per-day state for the map (today + 6 days)
    forecast_rows = []
    forecast_info = forecast_trail_drying(results, verbose=False) if results else None
    soil_ref = await asyncio.to_thread(fetch_soil_reference_for, results) if results else None
    second_opinion = soil_second_opinion(results, soil_ref) if soil_ref else None
    if second_opinion:
        logger.info("second opinion: %s", second_opinion)
    today = datetime.now().date()
    phase_today = [None] * len(point_status)
    for r in results:
        phase_today[r["idx"]] = r.get("phase")
    map_days = [MapDay(date=today.isoformat(), label="сегодня", level=verdict_level,
                       statuses=list(point_status),
                       moisture=[info.get("moisture_pct") for info in point_info],
                       phases=phase_today)]

    if forecast_info and forecast_info.get("daily_stats"):
        per_point = forecast_info.get("per_point", [])

        for ds in forecast_info["daily_stats"]:
            if len(forecast_rows) >= 7:
                break
            ds_date = datetime.strptime(ds["date"], "%Y-%m-%d").date()
            if ds_date <= today:
                continue  # today is already shown as the current status
            level = _day_level(ds)
            date_label = _day_label(ds_date, today)

            forecast_rows.append(ForecastRow(
                level=level,
                label=VERDICT_LABELS[level],
                date_str=date_label,
            ))

            if len(map_days) < 7:
                statuses = ["paved" if st == "paved" else "nodata" for st in point_status]
                moisture = [None] * len(point_status)
                phases = [None] * len(point_status)
                for point, by_date in per_point:
                    if ds["date"] in by_date:
                        i = point["idx"]
                        statuses[i], moisture[i], phases[i] = by_date[ds["date"]]
                map_days.append(MapDay(date=ds["date"], label=date_label, level=level,
                                       statuses=statuses, rain_mm=ds.get("avg_rain", 0.0),
                                       moisture=moisture, phases=phases))

    if all_paved:
        for k in range(1, 7):
            d = today + timedelta(days=k)
            map_days.append(MapDay(date=d.isoformat(), label=_day_label(d, today), level=4,
                                   statuses=list(point_status), moisture=[None] * len(point_status),
                                   phases=[None] * len(point_status)))

    _fill_model_layers(map_days, results, soil_ref)

    card_data = RouteCardData(
        route_name=route_name or "Маршрут",
        length_km=round(total_distance, 1),
        condition_index=ci,
        verdict_text=VERDICT_LABELS[verdict_level],
        verdict_level=verdict_level,
        dry_pct=dry_pct,
        wet_pct=wet_pct,
        mud_pct=mud_pct,
        swamp_pct=swamp_pct,
        forecast_rows=forecast_rows,
        points_sampled=len(sampled),
        points_analyzed=len(results),
        rain_now=rain_now,
        map_data=RouteMapData(
            track=[(p[0], p[1]) for p in points],
            points=[(s[3], st) for s, st in zip(sampled, point_status)],
            step_km=adaptive_sample_km(total_distance),
            days=map_days,
            info=point_info,
            second_opinion=second_opinion,
            rain_now=rain_now,
            snow_now=snow_now and not rain_now,
        ),
    )

    return card_data, None


def _fill_model_layers(map_days: list, results: list, soil_ref) -> None:
    """"Our model / Open-Meteo" layers for the Mini App: for each unpaved point and day,
    how much wetter than usual (45-day percentile) according to each model."""
    for day in map_days:
        n = len(day.statuses)
        day.our_rel, day.om_rel = [None] * n, [None] * n
        for k, r in enumerate(results):
            i = r["idx"]
            m = day.moisture[i] if i < len(day.moisture) else None
            if m is not None:
                day.our_rel[i] = our_relative(r.get("index_history"), m / 100)
            if soil_ref and k < len(soil_ref):
                day.om_rel[i] = om_relative(soil_ref[k], day.date)


def is_fresh(route: dict, max_min: int = REUSE_MIN, payload: dict = None) -> bool:
    """Whether the route's analysis is younger than max_min minutes, starts from today and
    has the current payload version. payload — the already loaded analysis, if any."""
    if not route.get("last_aid") or not route.get("analyzed_at"):
        return False
    age = datetime.now() - datetime.fromisoformat(route["analyzed_at"])
    if age.total_seconds() > max_min * 60:
        return False
    p = payload if payload is not None else analysis_store.load(route["last_aid"])
    return (bool(p) and p["days"][0]["date"] == datetime.now().date().isoformat()
            and p.get("version", 1) >= analysis_store.PAYLOAD_VERSION)


async def analyze_library_route(route: dict, progress=None) -> str:
    """Compute a route from the library and save the analysis. Returns the analysis id.
    WeatherLimitError is propagated; other errors are raised as RuntimeError."""
    card, err = await _analyze_gpx(route_library.gpx_path(route["id"]), progress or _no_progress, route["name"])
    if err or card is None or card.map_data is None:
        raise RuntimeError(err or "нет данных")
    aid = analysis_store.save(analysis_store.build_payload(route["name"], card))
    route_library.set_analysis(route["id"], aid)
    return aid
