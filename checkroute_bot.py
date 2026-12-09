#!/usr/bin/env python3
"""
CheckRoute — Telegram бот для проверки состояния маршрутов
Загрузи GPX файл — узнай, можно ли сейчас катать и когда высохнет.

Использование:
  1. Создай бота через @BotFather, получи токен
  2. export TELEGRAM_BOT_TOKEN="твой_токен"
  3. python trail_bot.py
"""

import asyncio
import json
import os
import logging
import tempfile
import time
from datetime import datetime, timedelta
from telegram import (Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto,
                      MenuButtonWebApp, WebAppInfo)
from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, filters, ContextTypes

from route_card import (
    RouteCardRenderer, RouteCardData, ForecastRow,
    compute_condition_index, verdict_from_ci,
    BatchCardRenderer, BatchCardData, BatchRouteRow,
)

from route_map import RouteMapData, MapDay, render_route_map, bad_stretches
import analysis_store

# Импортируем логику из v4
from trail_moisture_v4 import (
    parse_gpx,
    sample_points_by_distance,
    fetch_weather_data,
    fetch_surface_type,
    fetch_surface_types_batch,
    fetch_surface_and_forest_batch,
    fetch_weather_data_batch,
    fetch_forest_flags_batch,
    fetch_aspect_batch,
    fetch_clay_batch,
    soil_second_opinion,
    compute_slopes_for_sampled,
    apply_surface_modifiers,
    simulate_moisture,
    get_status,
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

# Настройка логирования
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)
# httpx на INFO пишет каждый запрос с полным URL, а в URL Telegram API — токен бота
logging.getLogger("httpx").setLevel(logging.WARNING)

ROUTES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "routes")

VERDICT_LABELS = {
    0: "ДОЖДЬ",
    1: "НЕЛЬЗЯ",
    2: "СКОРЕЕ НЕЛЬЗЯ",
    3: "СКОРЕЕ МОЖНО",
    4: "МОЖНО",
}

# Порог осадков для статуса ДОЖДЬ в прогнозе (мм, среднее по точкам маршрута)
RAIN_DAY_MM = float(os.getenv("RAIN_DAY_MM", "3"))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /start"""
    await update.message.reply_text(
        "🛤 <b>CheckRoute</b>\n\n"
        "Проверю твой маршрут — скажу, можно ли катать "
        "и когда высохнет.\n\n"
        "<b>Как использовать:</b>\n"
        "Просто отправь GPX файл\n\n"
        "<b>Команды:</b>\n"
        "/batch — сводка по всем маршрутам\n"
        "/help — справка",
        parse_mode='HTML'
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /help"""
    await update.message.reply_text(
        "🛤 <b>CheckRoute — Справка</b>\n\n"
        "<b>Как использовать:</b>\n"
        "Отправь GPX файл → получи отчёт\n"
        "/batch — сводка по всем маршрутам "
        "(сейчас · завтра · суббота)\n\n"
        "<b>Статусы трека:</b>\n"
        "☀️ СУХО — отлично\n"
        "🟠 ВЛАЖНО — скользко\n"
        "🔴 ГРЯЗЬ — грязно\n"
        "💀 МЕСИВО — жопа\n\n"
        "<b>Вердикты:</b>\n"
        "✅ МОЖНО\n"
        "🟢 СКОРЕЕ МОЖНО\n"
        "🟠 СКОРЕЕ НЕЛЬЗЯ\n"
        "🔴 НЕЛЬЗЯ\n"
        "🌧 ДОЖДЬ — в прогнозе осадки",
        parse_mode='HTML'
    )



# Адрес Mini App (https). Если задан — под картой кнопка интерактивной карты
# и кнопка меню бота.
WEBAPP_URL = os.getenv("WEBAPP_URL", "").rstrip("/")


def _days_keyboard(aid: str, days: list, selected: int) -> InlineKeyboardMarkup:
    """Кнопки дней (сегодня + 6) и, если настроено, кнопка Mini App."""
    buttons = []
    for i, day in enumerate(days):
        text = f"{VERDICT_EMOJI.get(day.level, '❓')} {day.label.capitalize()}"
        if i == selected:
            text = f"· {text} ·"
        buttons.append(InlineKeyboardButton(text, callback_data=f"d:{aid}:{i}"))
    rows = [buttons[:4], buttons[4:]] if len(buttons) > 4 else [buttons]
    if WEBAPP_URL:
        rows.append([InlineKeyboardButton(
            "🗺 Интерактивная карта", web_app=WebAppInfo(url=f"{WEBAPP_URL}/?a={aid}&d={selected}"))])
    return InlineKeyboardMarkup([r for r in rows if r])


VERDICT_SHORT = {0: "дождь", 1: "нельзя", 2: "скорее нельзя", 3: "скорее можно", 4: "можно"}


def _phase_share(day, phase: str) -> float:
    soil = [i for i, st in enumerate(day.statuses) if st not in ("paved", "nodata")]
    if not soil or not day.phases:
        return 0.0
    return sum(1 for i in soil if i < len(day.phases) and day.phases[i] == phase) / len(soil)


def _summary_caption(map_data: RouteMapData, day_idx: int, route_name: str = "") -> str:
    """Короткая сводка без цифр — детали на карте и в Mini App.

    📍 Арагви
    🔴 Сегодня нельзя
    🟢 Можно с пт 11.12
    🌅 Утром подморожено, к обеду раскиснет
    """
    days = map_data.days
    day = days[day_idx]
    ok = day.level >= 3
    lines = []
    if route_name:
        lines.append(f"📍 {route_name}")
    if day_idx == 0 and map_data.rain_now:
        lines.append("🌧 Сейчас идёт дождь")
    lines.append(f"{VERDICT_EMOJI.get(day.level, '')} {day.label.capitalize()} {VERDICT_SHORT[day.level]}")

    # Когда станет лучше (или хуже) — первый подходящий день после выбранного
    later = days[day_idx + 1:]
    if not ok:
        good = next((d for d in later if d.level >= 3), None)
        if good is not None:
            when = good.label if good.label == "завтра" else f"с {good.label}"
            lines.append(f"{VERDICT_EMOJI.get(good.level, '')} {VERDICT_SHORT[good.level].capitalize()} {when}")
        elif later:
            lines.append(f"До {days[-1].label} не просохнет")
    else:
        bad = next((d for d in later if d.level <= 2), None)
        if bad is not None:
            what = "дождь" if bad.level == 0 else "снова грязно"
            lines.append(f"⚠️ С {bad.label} {what}" if bad.label != "завтра" else f"⚠️ Завтра {what}")

    # Мерзлота и снег — только если касаются заметной части грунтовки
    if _phase_share(day, "frozen_am") >= 0.3:
        lines.append("🌅 Утром подморожено, к обеду раскиснет")
    elif _phase_share(day, "frozen") >= 0.3:
        lines.append("❄️ Подморожено — держит, пока не оттает")
    if _phase_share(day, "thaw") >= 0.3:
        lines.append("🫠 Оттаивает — грязь, вода не уходит")
    if _phase_share(day, "snow") >= 0.1:
        lines.append("🌨 Местами снег")

    so = map_data.second_opinion
    if day_idx == 0 and so and not so.get("agree", True):
        lines.append("🛰 Open-Meteo видит почву иначе — прогноз менее надёжен")
    return "\n".join(lines)


def _render_day_map(map_data: RouteMapData, day_idx: int, route_name: str = ""):
    """PNG карты и короткая подпись на выбранный день."""
    day = map_data.days[day_idx]
    day_data = map_data.for_day(day)
    stretches = bad_stretches(day_data)
    png = render_route_map(day_data, stretches=stretches,
                           title=f"{day.label.capitalize()} · {VERDICT_LABELS[day.level]}")
    return png, _summary_caption(map_data, day_idx, route_name)


async def send_route_result(reply_to, status_msg, card_data: RouteCardData):
    """Карта трека с короткой сводкой и кнопками дней.
    Если карта не получилась — карточка, как раньше."""
    map_data = card_data.map_data
    map_png = caption = keyboard = None
    if map_data is not None and map_data.days:
        try:
            await status_msg.edit_text("🗺 Рисую карту...")
        except Exception:
            pass
        try:
            map_png, caption = await asyncio.to_thread(_render_day_map, map_data, 0, card_data.route_name)
            aid = analysis_store.save(analysis_store.build_payload(card_data.route_name, card_data))
            keyboard = _days_keyboard(aid, map_data.days, 0)
        except Exception as e:
            logger.warning("Route map failed: %s", e)
            map_png = None
    try:
        await status_msg.delete()
    except Exception:
        pass
    if map_png:
        await reply_to.reply_photo(photo=map_png, caption=caption, reply_markup=keyboard)
    else:
        await reply_to.reply_photo(photo=RouteCardRenderer().render(card_data))


async def day_map_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кнопка дня под картой — перерисовать карту на этот день."""
    query = update.callback_query
    try:
        _, aid, idx = query.data.split(":")
        day_idx = int(idx)
    except ValueError:
        await query.answer()
        return
    payload = analysis_store.load(aid)
    if payload is None or day_idx >= len(payload["days"]):
        await query.answer("Анализ не найден — пришли GPX ещё раз", show_alert=True)
        return
    map_data = analysis_store.map_data_from_payload(payload)
    await query.answer(f"Рисую: {map_data.days[day_idx].label}")
    try:
        png, caption = await asyncio.to_thread(_render_day_map, map_data, day_idx,
                                               payload.get("route_name", ""))
        await query.edit_message_media(
            InputMediaPhoto(png, caption=caption),
            reply_markup=_days_keyboard(aid, map_data.days, day_idx),
        )
    except Exception as e:
        logger.warning("Day map failed: %s", e)


async def handle_gpx(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка GPX файла"""
    message = update.message
    document = message.document
    
    # Проверяем что это GPX
    if not document.file_name.lower().endswith('.gpx'):
        await message.reply_text("❌ Отправь GPX файл (с расширением .gpx)")
        return
    
    # Скачиваем файл
    status_msg = await message.reply_text("⏳ Загружаю файл...")

    gpx_path = None
    try:
        file = await context.bot.get_file(document.file_id)

        with tempfile.NamedTemporaryFile(suffix='.gpx', delete=False) as tmp:
            await file.download_to_drive(tmp.name)
            gpx_path = tmp.name

        # Анализируем
        await status_msg.edit_text("🔍 Анализирую маршрут...")

        route_name = os.path.splitext(document.file_name)[0].replace('_', ' ')
        card_data, error = await analyze_gpx(gpx_path, status_msg, route_name)

        if error:
            await status_msg.edit_text(error, parse_mode='HTML')
        else:
            await send_route_result(message, status_msg, card_data)

    except Exception as e:
        logger.error(f"Error processing GPX: {e}")
        await message.reply_text("❌ Ошибка обработки файла")
    finally:
        if gpx_path and os.path.exists(gpx_path):
            os.unlink(gpx_path)


DAYS_RU = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
VERDICT_EMOJI = {4: "✅", 3: "🟢", 2: "🟠", 1: "🔴", 0: "🌧"}


def _day_level(ds: dict) -> int:
    """Вердикт на день прогноза: 0 = дождь, 1…4 по доле грязи на грунтовке."""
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


async def analyze_gpx(gpx_path: str, message, route_name: str = ""):
    """
    Анализ GPX.
    Возвращает (RouteCardData, None) при успехе или (None, error_text) при ошибке.
    """
    try:
        return await _analyze_gpx(gpx_path, message, route_name)
    except WeatherLimitError as e:
        return None, e.user_message()


async def _analyze_gpx(gpx_path: str, message, route_name: str = ""):
    points = parse_gpx(gpx_path)
    if not points:
        return None, "❌ GPX файл пустой или повреждён"

    total_distance = sum(
        haversine_distance(points[i-1][0], points[i-1][1], points[i][0], points[i][1])
        for i in range(1, len(points))
    )

    sampled = sample_points_by_distance(points, adaptive_sample_km(total_distance))

    # Уклон для каждой точки из профиля высот GPX (ноль API-запросов)
    slope_degs = compute_slopes_for_sampled(points, sampled)

    header = f"📍 Точек: {len(points)}, длина: {total_distance:.1f} км\n"
    total = len(sampled)
    await message.edit_text(
        header + f"🔬 Анализирую {total} контрольных точек...\n⏳ 0/{total}"
    )

    # Иконки поверхностей для живого лога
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
    # Статус каждой контрольной точки для карты (включая асфальт и пропуски)
    point_status = ["nodata"] * len(sampled)

    lat_lon_pairs = [(lat, lon) for lat, lon, elev, dist_km in sampled]

    # Фаза 1а: покрытия + лесной полог — один запрос к Overpass вместо двух
    await message.edit_text(header + f"🗺 Запрашиваю покрытия и лесной полог для {total} точек...")
    surfaces, forest_flags = await asyncio.to_thread(fetch_surface_and_forest_batch, lat_lon_pairs)

    # Фаза 1б: аспект склона из SRTM DEM (Open-Elevation, один батч POST)
    await message.edit_text(header + "🧭 Определяю ориентацию склонов (DEM)...")
    aspect_degs = await asyncio.to_thread(fetch_aspect_batch, lat_lon_pairs)
    clay_pcts = await asyncio.to_thread(fetch_clay_batch, lat_lon_pairs)

    # Фаза 2: погода только для грунтовых точек (один запрос к Open-Meteo)
    unpaved_indices = [
        i for i, s in enumerate(surfaces)
        if s not in PAVED_SURFACES and s != "error"
    ]
    unpaved_pairs = [lat_lon_pairs[i] for i in unpaved_indices]

    weather_by_index: dict = {}
    rain_now = False
    rain_now_mm = 0.0
    if unpaved_pairs:
        await message.edit_text(
            header + f"🌦 Запрашиваю погоду для {len(unpaved_pairs)}/{total} грунтовых точек..."
        )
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
            rain_now, rain_now_mm = await asyncio.to_thread(
                check_current_rain_batch, unpaved_pairs
            )
        except WeatherLimitError:
            raise
        except Exception as e:
            logger.warning("Rain check error: %s", e)

    # Данные точек для подсказок в Mini App
    point_info = [{"surface": surfaces[i] if i < len(surfaces) else "error",
                   "forest": bool(forest_flags[i]) if i < len(forest_flags) else False,
                   "slope": round(slope_degs[i], 1) if i < len(slope_degs) else 0.0}
                  for i in range(len(sampled))]

    # Фаза 3: симуляция (чистые вычисления)
    await message.edit_text(header + "🔬 Симулирую влажность...")
    progress_lines: list[str] = []

    for idx, (lat, lon, elev, dist_km) in enumerate(sampled):
        surface   = surfaces[idx]
        is_forest = forest_flags[idx] if idx < len(forest_flags) else False
        slope_deg = slope_degs[idx]   if idx < len(slope_degs)   else 0.0
        _dem      = aspect_degs[idx]  if idx < len(aspect_degs)  else None
        aspect_deg, terrain_slope_deg = _dem if _dem is not None else (None, None)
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
                                                 clay_pct=clay_pcts[idx] if idx < len(clay_pcts) else None)
            state = simulate_moisture(weather, point_soil)
            status_label, status_key = state["status_label"], state["status_key"]
            logger.info(
                "point km=%.1f surface=%s forest=%s slope=%.1f° aspect=%s "
                "cap=%.2f desorpt=%.2f eto_f=%.2f ddf=%.1f clay=%.0f%% "
                "moisture=%.2f capacity=%.2f idx=%.2f frost=%s snow_cover=%.1f → %s",
                dist_km, surface, is_forest, slope_deg,
                f"{aspect_deg:.0f}°" if aspect_deg is not None else "flat",
                point_soil["capacity"], point_soil["desorptivity"],
                point_soil["eto_factor"], point_soil["degree_day_factor"], point_soil["clay_pct"],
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
            progress_lines.append(f"  км {dist_km:.1f} — {_surface_icon(surface)} {surface} → {status_label}")
        except Exception as e:
            errors += 1
            logger.warning(f"Point {idx} error: {e}")
            progress_lines.append(f"  км {dist_km:.1f} — ❌ ошибка")

    if not results:
        return None, "❌ Не удалось получить данные погоды ни для одной точки"

    agg = aggregate_status(results)
    dry_pct   = agg.get("dry",   {}).get("percent", 0)
    wet_pct   = agg.get("wet",   {}).get("percent", 0)
    mud_pct   = agg.get("mud",   {}).get("percent", 0)
    swamp_pct = agg.get("swamp", {}).get("percent", 0)

    ci = compute_condition_index(dry_pct, wet_pct, mud_pct, swamp_pct)
    _, verdict_level = verdict_from_ci(ci)

    # Если прямо сейчас или в ближайшие 2 часа идёт дождь — вердикт ДОЖДЬ
    if rain_now:
        verdict_level = 0
        logger.info("Rain now detected (%.2f mm/3h) — overriding verdict to ДОЖДЬ", rain_now_mm)

    # Строим строки прогноза — 7 дней хронологически,
    # и состояние каждой точки по дням для карты (сегодня + 6 дней)
    forecast_rows = []
    forecast_info = forecast_trail_drying(results, verbose=False)
    second_opinion = await asyncio.to_thread(soil_second_opinion, results)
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
                continue  # сегодня уже показан как текущий статус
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
        ),
    )

    return card_data, None


async def analyze_route_for_batch(gpx_path, tomorrow, saturday, sunday, on_progress=None):
    """Анализ одного маршрута для сводки. Возвращает dict или None.
    on_progress(done, total, dist_km, surface, status_label) вызывается после каждой точки.
    """
    points = parse_gpx(gpx_path)
    if not points:
        return None

    total_distance = sum(
        haversine_distance(points[i-1][0], points[i-1][1], points[i][0], points[i][1])
        for i in range(1, len(points))
    )
    sampled = sample_points_by_distance(points, adaptive_sample_km(total_distance))
    total = len(sampled)

    # Уклон из профиля высот GPX (ноль API-запросов)
    slope_degs = compute_slopes_for_sampled(points, sampled)

    # Текущее состояние по каждой точке — батч-вызовы вместо N*2
    lat_lon_pairs = [(lat, lon) for lat, lon, elev, dist_km in sampled]

    surfaces, forest_flags = await asyncio.to_thread(fetch_surface_and_forest_batch, lat_lon_pairs)
    aspect_degs            = await asyncio.to_thread(fetch_aspect_batch,             lat_lon_pairs)
    clay_pcts              = await asyncio.to_thread(fetch_clay_batch,               lat_lon_pairs)

    unpaved_indices = [
        i for i, s in enumerate(surfaces)
        if s not in PAVED_SURFACES and s != "error"
    ]
    unpaved_pairs = [lat_lon_pairs[i] for i in unpaved_indices]

    weather_by_index: dict = {}
    rain_now = False
    if unpaved_pairs:
        try:
            weather_batch = await asyncio.to_thread(
                fetch_weather_data_batch, unpaved_pairs, HISTORY_DAYS
            )
            for list_pos, orig_idx in enumerate(unpaved_indices):
                weather_by_index[orig_idx] = weather_batch[list_pos]
        except WeatherLimitError:
            raise
        except Exception as e:
            logger.warning("batch weather error for route %s: %s", gpx_path, e)
        try:
            rain_now, _ = await asyncio.to_thread(
                check_current_rain_batch, unpaved_pairs
            )
        except WeatherLimitError:
            raise
        except Exception as e:
            logger.warning("batch rain check error for route %s: %s", gpx_path, e)

    results = []
    for idx, (lat, lon, elev, dist_km) in enumerate(sampled):
        surface   = surfaces[idx]
        is_forest = forest_flags[idx] if idx < len(forest_flags) else False
        slope_deg = slope_degs[idx]   if idx < len(slope_degs)   else 0.0
        _dem      = aspect_degs[idx]  if idx < len(aspect_degs)  else None
        aspect_deg, terrain_slope_deg = _dem if _dem is not None else (None, None)
        status_label = None
        try:
            if surface == "error":
                if on_progress:
                    await on_progress(idx + 1, total, dist_km, "error", None)
                continue
            if surface in PAVED_SURFACES:
                if on_progress:
                    await on_progress(idx + 1, total, dist_km, surface, None)
                continue

            weather = weather_by_index.get(idx)
            if weather is None:
                if on_progress:
                    await on_progress(idx + 1, total, dist_km, surface, None)
                continue

            point_soil = apply_surface_modifiers(SOIL_PARAMS, surface,
                                                 is_forest=is_forest,
                                                 slope_deg=slope_deg,
                                                 aspect_deg=aspect_deg,
                                                 terrain_slope_deg=terrain_slope_deg,
                                                 clay_pct=clay_pcts[idx] if idx < len(clay_pcts) else None)
            state = simulate_moisture(weather, point_soil)
            status_label, status_key = state["status_label"], state["status_key"]
            logger.info(
                "batch point km=%.1f surface=%s forest=%s slope=%.1f° aspect=%s "
                "cap=%.2f desorpt=%.2f eto_f=%.2f ddf=%.1f clay=%.0f%% "
                "moisture=%.2f capacity=%.2f idx=%.2f frost=%s snow_cover=%.1f → %s",
                dist_km, surface, is_forest, slope_deg,
                f"{aspect_deg:.0f}°" if aspect_deg is not None else "flat",
                point_soil["capacity"], point_soil["desorptivity"],
                point_soil["eto_factor"], point_soil["degree_day_factor"], point_soil["clay_pct"],
                state["moisture"], state["capacity"], state["index"], state["phase"],
                state["snow_cover"],
                status_key,
            )
            results.append({
                "lat": lat, "lon": lon, "elevation": elev,
                "distance_km": dist_km,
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
                "is_forest":   is_forest,
                "slope_deg":   slope_deg,
                "aspect_deg":  aspect_deg,
                "surface": surface,
                "status_label": status_label,
                "status_key": status_key,
            })
        except Exception:
            pass
        if on_progress:
            await on_progress(idx + 1, total, dist_km, surface, status_label)

    if not results:
        return None

    # Агрегация текущего состояния
    agg = aggregate_status(results)
    today_dry   = agg.get("dry",   {}).get("percent", 0)
    today_wet   = agg.get("wet",   {}).get("percent", 0)
    today_mud   = agg.get("mud",   {}).get("percent", 0)
    today_swamp = agg.get("swamp", {}).get("percent", 0)
    today_ci = compute_condition_index(today_dry, today_wet, today_mud, today_swamp)
    _, today_level = verdict_from_ci(today_ci)
    if rain_now:
        today_level = 0

    # Прогноз — берём меньше точек чтобы не долбить API
    tomorrow_ci    = today_ci
    tomorrow_level = today_level
    saturday_ci    = today_ci
    saturday_level = today_level
    sunday_ci      = today_ci
    sunday_level   = today_level
    forecast_info = forecast_trail_drying(results, verbose=False)
    if forecast_info and forecast_info.get("daily_stats"):
        for ds in forecast_info["daily_stats"]:
            ds_date = datetime.strptime(ds["date"], "%Y-%m-%d").date()
            if ds.get("avg_rain", 0) >= RAIN_DAY_MM:
                ds_ci = None
                ds_level = 0
            else:
                ds_ci = compute_condition_index(ds["dry_pct"], ds["wet_pct"], ds["mud_pct"], ds["swamp_pct"])
                _, ds_level = verdict_from_ci(ds_ci)
            if ds_date == tomorrow:
                tomorrow_ci    = ds_ci if ds_ci is not None else 0
                tomorrow_level = ds_level
            if ds_date == saturday:
                saturday_ci    = ds_ci if ds_ci is not None else 0
                saturday_level = ds_level
            if ds_date == sunday:
                sunday_ci      = ds_ci if ds_ci is not None else 0
                sunday_level   = ds_level

    return {
        "today_ci": today_ci,
        "today_level": today_level,
        "tomorrow_ci": tomorrow_ci,
        "tomorrow_level": tomorrow_level,
        "saturday_ci": saturday_ci,
        "saturday_level": saturday_level,
        "sunday_ci": sunday_ci,
        "sunday_level": sunday_level,
    }


async def batch_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /batch — сводка по всем маршрутам из папки routes/"""
    if not os.path.isdir(ROUTES_DIR):
        await update.message.reply_text("❌ Папка routes/ не найдена")
        return

    gpx_files = sorted(f for f in os.listdir(ROUTES_DIR) if f.lower().endswith('.gpx'))
    if not gpx_files:
        await update.message.reply_text("❌ В папке routes/ нет GPX файлов")
        return

    # Целевые даты
    today = datetime.now().date()
    tomorrow = today + timedelta(days=1)
    days_to_sat = (5 - today.weekday()) % 7
    # Если суббота <= завтра — берём следующую, чтобы все колонки были разными
    saturday = today + timedelta(days=days_to_sat if days_to_sat > 1 else days_to_sat + 7)
    sunday   = saturday + timedelta(days=1)

    status_msg = await update.message.reply_text(
        f"📊 Анализирую {len(gpx_files)} маршрутов...\n"
        f"Это займёт несколько минут ☕"
    )

    route_results = []
    done_lines: list[str] = []
    total_files = len(gpx_files)
    limit_error = None

    for file_idx, gpx_file in enumerate(gpx_files):
        route_name = os.path.splitext(gpx_file)[0].replace('_', ' ')
        gpx_path = os.path.join(ROUTES_DIR, gpx_file)

        _last_progress_update = [0.0]

        async def on_point_progress(done, total_pts, dist_km, surface, status_label):
            # Обновляем каждые 10 точек + троттлинг 3 сек
            if done % 10 != 0 and done < total_pts:
                return
            now = time.monotonic()
            if done < total_pts and now - _last_progress_update[0] < 3.0:
                return
            _last_progress_update[0] = now
            log_tail = "\n".join(done_lines[-5:])
            try:
                await status_msg.edit_text(
                    f"📊 Анализирую {file_idx + 1}/{total_files}: {route_name}\n"
                    f"точки {done}/{total_pts}"
                    + (("\n\n" + log_tail) if log_tail else "")
                )
            except Exception:
                pass

        try:
            result = await analyze_route_for_batch(
                gpx_path, tomorrow, saturday, sunday, on_progress=on_point_progress
            )
            if result:
                result["name"] = route_name
                result["gpx_file"] = gpx_file
                route_results.append(result)
                verdict_text, _ = verdict_from_ci(result["today_ci"])
                done_lines.append(f"  {route_name} — {verdict_text}")
            else:
                done_lines.append(f"  {route_name} — ⚠️ нет данных")
        except WeatherLimitError as e:
            limit_error = e
            break
        except Exception as e:
            logger.error(f"Batch error for {gpx_file}: {e}")
            done_lines.append(f"  {route_name} — ❌ ошибка")

    if not route_results:
        await status_msg.edit_text(
            limit_error.user_message() if limit_error
            else "❌ Не удалось проанализировать ни одного маршрута"
        )
        return

    # Сортируем: лучшие сверху (выше level = лучше, ниже ci = лучше)
    route_results.sort(key=lambda r: (-r["today_level"], r["today_ci"]))

    sat_label = f"Сб {saturday.strftime('%d.%m')}"
    sun_label = f"Вс {sunday.strftime('%d.%m')}"

    # Строим данные для картинки
    batch_data = BatchCardData(
        date_str   = today.strftime('%d.%m.%Y'),
        col3_label = sat_label,
        col4_label = sun_label,
        routes     = [
            BatchRouteRow(
                name           = r["name"],
                today_ci       = r["today_ci"],
                today_level    = r["today_level"],
                tomorrow_ci    = r["tomorrow_ci"],
                tomorrow_level = r["tomorrow_level"],
                saturday_ci    = r["saturday_ci"],
                saturday_level = r["saturday_level"],
                sunday_ci      = r["sunday_ci"],
                sunday_level   = r["sunday_level"],
            )
            for r in route_results
        ],
    )
    png = BatchCardRenderer().render(batch_data)

    # Inline-кнопки для перехода к детальному анализу маршрута
    verdict_emoji = {4: "✅", 3: "🟢", 2: "🟠", 1: "🔴", 0: "🌧"}

    # Загружаем Komoot-ссылки если есть
    komoot_urls: dict = {}
    routes_json = os.path.join(ROUTES_DIR, "routes.json")
    if os.path.isfile(routes_json):
        try:
            with open(routes_json, encoding="utf-8") as _f:
                komoot_urls = json.load(_f)
        except Exception:
            pass

    # Кнопки: каждый маршрут — отдельная строка [✅ Название] [🌐]
    kbd_buttons = []
    for r in route_results:
        e     = verdict_emoji.get(r["today_level"], "❓")
        label = f"{e} {r['name'][:22]}"
        row   = [InlineKeyboardButton(label, callback_data=f"r:{r['gpx_file'][:61]}")]
        url   = komoot_urls.get(r["gpx_file"], "")
        if url:
            row.append(InlineKeyboardButton("🌐", url=url))
        kbd_buttons.append(row)

    reply_markup = InlineKeyboardMarkup(kbd_buttons)

    try:
        await status_msg.delete()
    except Exception:
        pass
    await update.message.reply_photo(photo=png, reply_markup=reply_markup)
    if limit_error:
        await update.message.reply_text(
            f"Проанализировано {len(route_results)} из {total_files} маршрутов.\n"
            + limit_error.user_message()
        )


async def route_detail_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Нажатие на кнопку маршрута из /batch — запускает детальный анализ"""
    query = update.callback_query
    await query.answer()

    gpx_file = query.data[2:]  # убираем префикс "r:"
    gpx_path = os.path.join(ROUTES_DIR, gpx_file)

    if not os.path.isfile(gpx_path):
        await query.message.reply_text("❌ Файл маршрута не найден")
        return

    route_name = os.path.splitext(gpx_file)[0].replace('_', ' ')
    status_msg = await query.message.reply_text(f"🔍 Анализирую {route_name}...")

    card_data, error = await analyze_gpx(gpx_path, status_msg, route_name)

    if error:
        await status_msg.edit_text(error, parse_mode='HTML')
    else:
        await send_route_result(query.message, status_msg, card_data)


async def _post_init(application: Application) -> None:
    """Кнопка меню рядом с полем ввода открывает Mini App (если настроена)."""
    if not WEBAPP_URL:
        return
    try:
        await application.bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Карта", web_app=WebAppInfo(url=f"{WEBAPP_URL}/"))
        )
    except Exception as e:
        logger.warning("set_chat_menu_button failed: %s", e)


async def app_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /app — открыть Mini App со списком последних маршрутов."""
    if not WEBAPP_URL:
        await update.message.reply_text("Mini App не настроен (нет WEBAPP_URL)")
        return
    await update.message.reply_text(
        "🗺 Последние маршруты",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
            "Открыть", web_app=WebAppInfo(url=f"{WEBAPP_URL}/"))]]),
    )


def main():
    """Запуск бота"""
    token = os.environ.get('TELEGRAM_BOT_TOKEN')
    
    if not token:
        print("❌ Установи переменную окружения TELEGRAM_BOT_TOKEN")
        print("   export TELEGRAM_BOT_TOKEN='твой_токен_от_BotFather'")
        return
    
    print("🛤 Запускаю CheckRoute...")
    
    # Создаём приложение
    app = Application.builder().token(token).post_init(_post_init).build()
    
    # Регистрируем обработчики
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("batch", batch_command))
    app.add_handler(CommandHandler("app", app_command))
    app.add_handler(CallbackQueryHandler(route_detail_callback, pattern="^r:"))
    app.add_handler(CallbackQueryHandler(day_map_callback, pattern="^d:"))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_gpx))
    
    # Запускаем
    print("✅ CheckRoute запущен. Ctrl+C для остановки.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
