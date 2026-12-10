#!/usr/bin/env python3
"""
Trail Moisture Index Calculator v4
С поддержкой GPX треков — анализ множества точек вдоль маршрута.

Использование:
  python trail_moisture_v4.py --gpx trail.gpx
  python trail_moisture_v4.py --gpx trail.gpx --soil chernozem
  python trail_moisture_v4.py --gpx trail.gpx --sample-km 3
"""

import logging
import re
import time
import requests
from datetime import datetime, timedelta
import argparse
import hashlib
import json
import math
import os

logger = logging.getLogger(__name__)
import gpxpy
from collections import defaultdict


SOIL_PARAMS = {
    "capacity": 15.0,
    "desorptivity": 3.5,
    "stage1_ratio": 0.5,
    # Гравитационный дренаж: вода сверх полевой влагоёмкости (доля от capacity)
    # уходит вглубь, drainage_rate — доля излишка за сутки. Без дренажа вода
    # покидает слой только испарением, и зимой (ETo < 1 мм/день) грунт не сохнет.
    "field_capacity_ratio": 0.6,
    "drainage_rate": 0.5,
}

# Сколько дней истории погоды прогонять перед текущим днём (разгон модели).
# Зимой испарение мало, и дожди трёхнедельной давности ещё сидят в грунте.
HISTORY_DAYS = 45

# Границы статусов по индексу влажности (wetness_index, 0…1). Индекс — это
# влажность слоя, пересчитанная так, что границы одинаковы для любой почвы:
# реальные пороги зависят от текстуры (см. apply_texture).
STATUS_THRESHOLDS = [
    (0.20, "☀️ СУХО", "dry"),
    (0.45, "🟠 ВЛАЖНО", "wet"),
    (0.75, "🔴 ГРЯЗЬ", "mud"),
    (1.00, "💀 МЕСИВО", "swamp"),
]

# ── Текстура почвы ────────────────────────────────────────────────────────────
# Доля глины (SoilGrids, 0–5 см) задаёт полевую влагоёмкость (FC), скорость
# дренажа, скорость высыхания и порог «непроезжаемо».
#   Порог проходимости: θ ≤ 0.95·FC для песков … 0.85·FC для глин
#   (Devine, Dahlke & O'Geen 2022, Soil & Tillage Research; правила лесозаготовок
#   Зап. Австралии). Глине FC выше и до порога её доводит только испарение —
#   дренаж останавливается выше (Dexter & Bird 2001).
DEFAULT_CLAY_PCT = 25.0   # суглинок — если SoilGrids не знает точку


def _by_clay(clay: float, sandy: float, clayey: float, lo: float = 10.0, hi: float = 45.0) -> float:
    t = min(1.0, max(0.0, (clay - lo) / (hi - lo)))
    return sandy + (clayey - sandy) * t


def apply_texture(soil_params: dict, clay_pct) -> dict:
    """Параметры, зависящие от доли глины, %. None → суглинок по умолчанию."""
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


# ── Мёрзлый грунт ─────────────────────────────────────────────────────────────
# Глубина промерзания/оттаивания по упрощённому уравнению Стефана:
#   z = K·√(n·DD), DD — сумма градусо-суток мороза (оттепели), n — коэффициент
#   «воздух → поверхность» (снег изолирует). K≈5.6 см/√(°C·сут) для влажного
#   суглинка, Стефан завышает — берём 4.
# Правила проходимости — по FASST (Frankenstein & Koenig 2004, ERDC/CRREL SR-04-1):
#   промёрзло ≥ несколько см и сверху не оттаяло → держит;
#   оттаял тонкий слой поверх мерзлоты → худшая грязь: вода не уходит вниз.
FROST_K_CM = 4.0
FROST_SOLID_CM = 3.0      # мерзлота держит велосипед
THAW_WET_CM = 1.0         # оттаявший сверху слой уже пачкается
SNOW_INSULATES_MM = 50.0  # снег глубже 5 см заметно изолирует грунт


DAY_THAW_TMAX = 1.0       # днём выше — верх мерзлоты к обеду оттаивает


def _update_frost(frost, temp_mean: float, snow_cover_mm: float, t_max: float = None):
    """Шаг суток. frost = (F, T): накопленный мороз и оттепель, °C·сут.
    Возвращает новый (F, T) и фазу:
      None        — мерзлоты нет;
      "frozen"    — промёрзло и днём не оттаивает — держит;
      "frozen_am" — промёрзло, но днём выше +1 °C: утром держит, к обеду грязь;
      "thaw"      — оттаял слой поверх мерзлоты — грязь, вода не уходит;
      "snow"      — лежит снег глубже 5 см: статус по влажности грунта, отдельная пометка."""
    F, T = frost
    snowy = snow_cover_mm > SNOW_INSULATES_MM
    if temp_mean < 0:
        dd = -temp_mean * (0.3 if snowy else 0.7)
        refreeze = min(T, dd)          # сначала промерзает оттаявший верх
        T -= refreeze
        F += dd - refreeze
    elif temp_mean > 0 and F > 0:
        T += temp_mean * (0.2 if snowy else 1.0)
        if T >= F:                     # оттаяло на всю глубину промерзания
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
    """Влажность, приведённая к общей шкале статусов (0…1, границы 0.20/0.45/0.75).

    Опорные точки в долях ёмкости слоя, FC — полевая влагоёмкость:
      0.4·FC → 0.20 (суше — сухо), mud_from_fc·FC → 0.45 (начало грязи),
      FC + 0.4·(1−FC) → 0.75 (вода стоит — месиво).
    Мерзлота: «frozen» — твёрдо (не выше «сухо»); «thaw» и «frozen_am» —
    не ниже грязи, если грунт не сухой (оценка на середину дня)."""
    r = moisture / capacity if capacity else 0.0
    if "mud_from_fc" not in soil_params:
        idx = r                                     # старые параметры без текстуры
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
    """(label, key) статуса по индексу влажности."""
    for threshold, label, key in STATUS_THRESHOLDS:
        if index < threshold:
            return label, key
    return STATUS_THRESHOLDS[-1][1], STATUS_THRESHOLDS[-1][2]


def haversine_distance(lat1, lon1, lat2, lon2):
    """Расстояние между двумя точками в км (формула Haversine)"""
    R = 6371  # радиус Земли в км
    
    lat1, lon1, lat2, lon2 = map(math.radians, [lat1, lon1, lat2, lon2])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    
    a = math.sin(dlat/2)**2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon/2)**2
    c = 2 * math.asin(math.sqrt(a))
    
    return R * c


def parse_gpx(gpx_file):
    """Парсим GPX файл, возвращаем список точек [(lat, lon, elevation), ...]"""
    with open(gpx_file, 'r') as f:
        gpx = gpxpy.parse(f)
    
    points = []
    for track in gpx.tracks:
        for segment in track.segments:
            for point in segment.points:
                points.append((point.latitude, point.longitude, point.elevation or 0))
    
    # Если нет треков, пробуем маршруты
    if not points:
        for route in gpx.routes:
            for point in route.points:
                points.append((point.latitude, point.longitude, point.elevation or 0))
    
    # Если нет маршрутов, пробуем waypoints
    if not points:
        for point in gpx.waypoints:
            points.append((point.latitude, point.longitude, point.elevation or 0))
    
    return points


def adaptive_sample_km(total_km: float) -> float:
    """Фиксированный шаг выборки 0.2 км для максимальной точности."""
    return 0.3


def sample_points_by_distance(points, sample_km=5.0):
    """
    Выбираем точки через каждые sample_km километров.
    Возвращаем список (lat, lon, elevation, distance_km).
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
        
        # Если прошли ещё sample_km от последней точки
        if cumulative_distance - last_sample_distance >= sample_km:
            sampled.append((lat2, lon2, elev2, cumulative_distance))
            last_sample_distance = cumulative_distance
    
    # Добавляем последнюю точку если она не слишком близко к предыдущей
    last_point = points[-1]
    if cumulative_distance - last_sample_distance > sample_km * 0.3:
        sampled.append((last_point[0], last_point[1], last_point[2], cumulative_distance))
    
    return sampled


# Покрытия, которые не имеют смысла анализировать (грязи там нет)
PAVED_SURFACES = {"asphalt", "paved", "concrete", "sett"}


def get_point_at_distance(points, target_dist_km):
    """
    Возвращает (lat, lon, elev, cum_dist) — точку трека на расстоянии
    target_dist_km от начала. None если target_dist_km за пределами трека.
    """
    cum = 0.0
    for i in range(1, len(points)):
        d = haversine_distance(points[i-1][0], points[i-1][1], points[i][0], points[i][1])
        cum += d
        if cum >= target_dist_km:
            return points[i][0], points[i][1], points[i][2], cum
    return None



class WeatherLimitError(Exception):
    """Open-Meteo исчерпал часовой/дневной лимит — повторять запросы бессмысленно."""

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
    """429 от Open-Meteo с часовым/дневным лимитом → WeatherLimitError (минутный ретраим)."""
    try:
        reason = resp.json().get("reason", "")
    except ValueError:
        return
    if "Hourly" in reason or "Daily" in reason:
        logger.warning("Open-Meteo: %s", reason)
        raise WeatherLimitError(reason)


def _http_get_retry(url, params=None, timeout=60, max_retries=10, base_delay=2):
    """
    GET-запрос с экспоненциальным backoff. Долбит до победного.
    Ретраит на 429 / 503 / 504 / timeout / сетевые ошибки.
    На не-ретраишных кодах (4xx кроме 429) сразу бросает исключение.
    max_retries=10: суммарное ожидание до ~6 минут при цепочке неудач.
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
                logger.warning("GET %s HTTP %s, retry %d/%d через %ds",
                               url.split("?")[0], resp.status_code,
                               attempt + 1, max_retries, delay)
                time.sleep(delay)
                continue
            raise Exception(f"HTTP {resp.status_code}: {resp.text[:200]}")
        except WeatherLimitError:
            raise
        except requests.exceptions.Timeout:
            delay = min(base_delay * (2 ** attempt), 120)
            logger.warning("GET %s timeout, retry %d/%d через %ds",
                           url.split("?")[0], attempt + 1, max_retries, delay)
            time.sleep(delay)
        except Exception as e:
            if attempt < max_retries - 1:
                delay = min(base_delay * (2 ** attempt), 120)
                logger.warning("GET %s: %s, retry %d/%d через %ds",
                               url.split("?")[0], e, attempt + 1, max_retries, delay)
                time.sleep(delay)
            else:
                raise
    raise Exception(f"GET {url.split('?')[0]} не ответил за {max_retries} попыток")


def _http_post_retry(url, json=None, data=None, timeout=60, max_retries=8, base_delay=2):
    """POST-запрос с экспоненциальным backoff."""
    for attempt in range(max_retries):
        try:
            resp = requests.post(url, json=json, data=data, timeout=timeout)
            if resp.status_code == 200:
                return resp
            if resp.status_code in (429, 503, 504):
                delay = min(base_delay * (2 ** attempt), 120)
                logger.warning("POST %s HTTP %s, retry %d/%d через %ds",
                               url, resp.status_code, attempt + 1, max_retries, delay)
                time.sleep(delay)
                continue
            raise Exception(f"HTTP {resp.status_code}: {resp.text[:200]}")
        except requests.exceptions.Timeout:
            delay = min(base_delay * (2 ** attempt), 120)
            logger.warning("POST %s timeout, retry %d/%d через %ds",
                           url, attempt + 1, max_retries, delay)
            time.sleep(delay)
        except Exception as e:
            if attempt < max_retries - 1:
                delay = min(base_delay * (2 ** attempt), 120)
                logger.warning("POST %s: %s, retry %d/%d через %ds",
                               url, e, attempt + 1, max_retries, delay)
                time.sleep(delay)
            else:
                raise
    raise Exception(f"POST {url} не ответил за {max_retries} попыток")


def fetch_weather_data(lat, lon, days_back=14):
    """Получаем данные погоды из Open-Meteo"""
    end_date = datetime.now().strftime("%Y-%m-%d")
    start_date = (datetime.now() - timedelta(days=days_back)).strftime("%Y-%m-%d")
    
    url = "https://archive-api.open-meteo.com/v1/archive"
    params = {
        "latitude": lat,
        "longitude": lon,
        "start_date": start_date,
        "end_date": end_date,
        "daily": ",".join([
            "temperature_2m_mean",
            "rain_sum",
            "snowfall_sum",
            "et0_fao_evapotranspiration",
        ]),
        "timezone": "auto"
    }
    
    return _http_get_retry(url, params=params, timeout=30).json()


def fetch_forecast(lat, lon, days_ahead=16):
    """Получаем прогноз погоды"""
    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": lat,
        "longitude": lon,
        "daily": ",".join([
            "temperature_2m_max",
            "temperature_2m_min",
            "rain_sum",
            "snowfall_sum",
            "et0_fao_evapotranspiration",
            "wind_speed_10m_mean",
        ]),
        "forecast_days": days_ahead,
        "timezone": "auto"
    }

    return _http_get_retry(url, params=params, timeout=30).json()


def _simulate_day(temp_mean, rain, snowfall_cm, eto, surface_moisture, snow_cover, wet_index,
                  stage2_days, soil_params, *, wind_speed=None, frost_phase=None):
    """Один шаг симуляции влажности (один день).

    stage2_days — счётчик последовательных суток в Stage 2 (Philip's formula).
    Сбрасывается в 0 при переходе обратно в Stage 1 или под снегом.
    Источник: Philip (1957), Stroosnijder (1987).
    DESORPTIVITY [мм/√день] верифицируем: суглинок 2–4, песок 5–8, глина 0.5–1.5.

    soil_params ключи (помимо базовых capacity/desorptivity/stage1_ratio):
      eto_factor        — лесной полог × аспект-коэффициент испарения (по умолчанию 1.0)
      rain_factor       — перехват осадков кронами (по умолчанию 1.0)
      snow_factor       — доля талой воды, достигающей поверхности (по умолчанию 1.0)
      degree_day_factor — степень-день таяния снега мм/°С/день (по умолчанию 3.0);
                          модифицируется аспектом: юг→4.0, север→1.5 (Rango & Martinec 1995)
      is_forest         — bool, для Stage 2 wind bonus (под пологом ветер не сушит)

    wind_speed — скорость ветра м/с (wind_speed_10m_mean из Open-Meteo).
    Используется ТОЛЬКО в Stage 2 на открытых (не лесных) точках: конвекция у
    поверхности ускоряет испарение в первые дни Stage 2 (пока поверхность ещё влажная).
    Stage 1 уже содержит ветер через ETO (Penman-Monteith), двойной счёт исключён.
    Максимальный бонус 0.2 мм/день при ветре ≥8 м/с, только первые 5 суток Stage 2.

    wet_index ∈ [0, 1] — экспоненциальная память о последних дождях.
    После фикса Stage 2 (переход на stage2_days) wet_index НЕ участвует в расчёте
    испарения. Вычисляется и сохраняется как диагностическая метрика (UI, логи).
    """
    DESORPTIVITY      = soil_params["desorptivity"]
    CAPACITY          = soil_params["capacity"]
    STAGE1_THRESHOLD  = CAPACITY * soil_params["stage1_ratio"]
    SNOW_FACTOR       = soil_params.get("snow_factor",       1.0)
    ETO_FACTOR        = soil_params.get("eto_factor",        1.0)
    RAIN_FACTOR       = soil_params.get("rain_factor",       1.0)
    DEGREE_DAY_FACTOR = soil_params.get("degree_day_factor", 3.0)
    IS_FOREST         = soil_params.get("is_forest",         False)

    # Перехват осадков пологом (лес: −20%)
    rain = rain * RAIN_FACTOR

    snowfall_mm = snowfall_cm * 10
    water_input = rain

    snow_cover += snowfall_mm
    if temp_mean > 0 and snow_cover > 0:
        # Degree-day таяние: фактор модифицируется аспектом склона
        # юг: 4.0 мм/°С/день, север: 1.5, восток/запад/равнина: 3.0
        # Источник: Rango & Martinec (1995)
        melt_potential = temp_mean * DEGREE_DAY_FACTOR
        snow_water     = snow_cover * 0.1   # SWE = 10% глубины снега
        actual_melt    = min(snow_water, melt_potential)
        snow_cover    -= actual_melt * 10
        snow_cover     = max(0, snow_cover)
        water_input   += actual_melt * SNOW_FACTOR

    # Плавное обновление wet_index
    rain_signal = water_input / (water_input + 5.0) if water_input > 0 else 0.0
    wet_index = min(1.0, wet_index * 0.85 + rain_signal)

    if snow_cover * SNOW_FACTOR > 5:
        evaporation = 0.05
        stage2_days = 0

    elif surface_moisture > STAGE1_THRESHOLD:
        # Stage 1: испарение ограничено атмосферой (Penman-Monteith).
        # ETO_FACTOR объединяет: лесной полог (0.35) × аспект (0.6–1.2).
        # Ветер уже в ETO — двойной счёт не нужен.
        evaporation = eto * 0.9 * ETO_FACTOR
        stage2_days = 0

    else:
        # Stage 2: испарение ограничено почвенной диффузией (Philip 1957)
        # dE(t) = S × (√t − √(t−1)), t — реальные сутки в Stage 2
        stage2_days += 1
        str_factor  = math.sqrt(stage2_days) - math.sqrt(stage2_days - 1)
        evaporation = DESORPTIVITY * str_factor

        # Wind bonus Stage 2: ветер ускоряет конвективное испарение с влажной поверхности
        # только на открытых точках (не лес), только первые 5 суток (поверхность ещё влажная)
        # max +0.2 мм/день при ветре ≥8 м/с
        if not IS_FOREST and wind_speed is not None and wind_speed > 4.0 and stage2_days <= 5:
            wind_bonus  = 0.2 * min(1.0, (wind_speed - 4.0) / 4.0)
            evaporation = evaporation + wind_bonus

        # Почва не может испарять больше, чем позволяет атмосфера (Ritchie 1972):
        # Stage 2 ограничен потенциалом Stage 1. Без этого зимой (ETo 0.2–1 мм/день)
        # формула Philip давала испарение в разы выше физически возможного.
        evaporation = min(evaporation, eto * 0.9 * ETO_FACTOR)

    if frost_phase == "frozen":
        evaporation *= 0.3   # со льда — только сублимация

    evaporation       = min(evaporation, surface_moisture)
    surface_moisture  = surface_moisture + water_input - evaporation
    surface_moisture  = max(0, min(surface_moisture, CAPACITY))

    # Гравитационный дренаж излишка над полевой влагоёмкостью.
    # Под мерзлотой воде некуда уходить — дренажа нет (под снегом грунт обычно талый).
    field_capacity = CAPACITY * soil_params.get("field_capacity_ratio", 1.0)
    if frost_phase in (None, "snow") and surface_moisture > field_capacity:
        surface_moisture -= (surface_moisture - field_capacity) * soil_params.get("drainage_rate", 0.0)

    return surface_moisture, snow_cover, wet_index, stage2_days


def simulate_moisture(weather_data, soil_params):
    """Симуляция влажности поверхностного слоя по историческим данным."""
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
        # Последний день, уже учтённый в состоянии; прогноз начинается со следующего
        "last_date": daily["time"][-1] if daily["time"] else None,
        "frost": frost,
        "phase": phase,
        "index": index,
        "index_history": index_history,   # индекс по дням истории, для сверки с Open-Meteo
        "status_label": status_label,
        "status_key": status_key,
    }


def simulate_forecast(initial_state, forecast_data, soil_params):
    """Симуляция с прогнозом погоды, возвращает результаты по дням."""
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
        # Дни, уже прогнанные по истории (обычно сегодня), не считаем повторно
        if last_date is not None and daily["time"][i] <= last_date:
            continue
        temp_mean  = ((daily["temperature_2m_max"][i] or 0) + (daily["temperature_2m_min"][i] or 0)) / 2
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


# Как OSM surface влияет на физику симуляции:
# capacity_mult     — удержание воды относительно суглинка (dirt=1.0, ~35–45% VWC)
#                     gravel ~3–5% VWC → 0.15; sand ~10–25% VWC → 0.40
#                     Источник: Cornell NRCCA, Oklahoma State Extension, IAEA TCS-30
# desorptivity_mult — скорость высыхания Stage 2 (сорптивность Philip)
#                     sand S≈4 мм·с⁻¹/², loam S≈1, clay S≈0.1; gravel free-draining
#                     Источник: Leeds-Harrison et al. (1994), Youngs (1968)
# snow_factor       — доля snow_cover, реально блокирующая испарение
#                     = 1 − runoff_coeff (Rational Method / USDA TR-55)
#                     gravel C≈0.7 → snow_factor≈0.25; bare soil C≈0.35 → snow_factor≈0.75
#                     Источник: USDA TR-55 Table 2-2a, California Water Boards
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
_PAVED_HIGHWAY_TYPES = {
    "motorway", "trunk", "primary", "secondary", "tertiary",
    "motorway_link", "trunk_link", "primary_link", "secondary_link", "tertiary_link",
    "residential", "living_street", "service", "road",
}


def _overpass_wait_for_slot(timeout: int = 60) -> bool:
    """
    Проверяет статус Overpass API и ждёт освобождения слота.
    Возвращает True если слот доступен или статус-страница недоступна (оптимистично).
    Возвращает False только если сервер явно сообщает об ожидании и timeout истёк.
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
                        "Overpass status page недоступна (%d попыток, HTTP %s), продолжаем",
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
                    logger.info("Overpass: слот через %.0fs, ждём...", wait)
                    time.sleep(min(wait, deadline - time.time()))
                    continue
                except ValueError:
                    pass
            # Формат ответа неизвестен — продолжаем оптимистично
            logger.warning("Overpass status нераспознан, продолжаем: %.150s", text[:150])
            return True
        except Exception as e:
            consecutive_failures += 1
            logger.warning("Overpass status check failed (%d): %s", consecutive_failures, e)
            if consecutive_failures >= 3:
                logger.warning("Overpass status недоступен, продолжаем запрос")
                return True
            time.sleep(3)
    return False


def _overpass_post(query: str, timeout: int) -> requests.Response:
    """POST-запрос к Overpass; при ошибках сервера пробует резервные серверы."""
    urls = [OVERPASS_URL] + OVERPASS_FALLBACK_URLS
    last_resp = None
    last_exc = None
    for url in urls:
        try:
            resp = requests.post(url, data={"data": query}, timeout=timeout,
                                 headers=_OVERPASS_HEADERS)
            if resp.status_code == 200:
                # Некоторые зеркала при поломке отдают 200 с HTML-страницей ошибки
                # вместо JSON — считаем это отказом сервера и идём к следующему.
                try:
                    resp.json()
                    return resp
                except ValueError:
                    m = re.search(r"Error</strong>:\s*([^<]+)", resp.text)
                    reason = m.group(1).strip() if m else resp.text[:150]
                    last_exc = ValueError(f"Overpass {url} вернул не JSON: {reason}")
                    logger.warning("Overpass %s вернул 200, но не JSON (%s), пробуем следующий",
                                   url, reason)
                    continue
            if resp.status_code not in _OVERPASS_RETRY_CODES:
                return resp
            last_resp = resp
            logger.warning("Overpass %s вернул HTTP %s, пробуем следующий", url, resp.status_code)
        except Exception as e:
            last_exc = e
            logger.warning("Overpass %s недоступен: %s, пробуем следующий", url, e)
    if last_resp is not None:
        return last_resp
    raise last_exc


def fetch_surface_types_batch(lat_lon_pairs: list) -> list:
    """
    Один Overpass-запрос для всех точек разом (union around-queries).
    Возвращает список поверхностей в том же порядке, что и входные точки.
    """
    if not lat_lon_pairs:
        return []

    clauses = "".join(
        f"way(around:30,{lat},{lon})[highway];"
        for lat, lon in lat_lon_pairs
    )
    query = f"[out:json][timeout:90];({clauses});out body geom;"

    if not _overpass_wait_for_slot(timeout=90):
        logger.warning("fetch_surface_types_batch: no Overpass slot → all error")
        return ["error"] * len(lat_lon_pairs)

    elements = None
    for attempt in range(3):
        try:
            resp = _overpass_post(query, timeout=90)
        except Exception as e:
            logger.warning("fetch_surface_types_batch exception attempt %d: %s", attempt + 1, e)
            return ["error"] * len(lat_lon_pairs)

        if resp.status_code == 429:
            logger.warning("fetch_surface_types_batch: 429, waiting for slot...")
            if not _overpass_wait_for_slot(timeout=90):
                return ["error"] * len(lat_lon_pairs)
            continue

        if resp.status_code in (502, 503, 504):
            wait = 5 * (attempt + 1)
            logger.warning("fetch_surface_types_batch HTTP %s, retry in %ds", resp.status_code, wait)
            time.sleep(wait)
            continue

        if resp.status_code != 200:
            logger.warning("fetch_surface_types_batch HTTP %s → all error", resp.status_code)
            return ["error"] * len(lat_lon_pairs)

        elements = resp.json().get("elements", [])
        break

    if elements is None:
        return ["error"] * len(lat_lon_pairs)

    results = [
        _find_surface_for_point(lat, lon, elements, radius_m=30)
        for lat, lon in lat_lon_pairs
    ]
    return results


def _find_surface_for_point(lat: float, lon: float, ways: list, radius_m: float) -> str:
    """Определяет тип покрытия для точки по предзагруженным OSM way-элементам с геометрией."""
    nearby = []
    for el in ways:
        geom = el.get("geometry", [])
        if not geom:
            continue
        min_dist_km = min(
            haversine_distance(lat, lon, node["lat"], node["lon"])
            for node in geom
        )
        if min_dist_km * 1000 <= radius_m:
            nearby.append((min_dist_km, el))

    if not nearby:
        logger.debug("_find_surface (%.5f, %.5f) no ways within %dm → ground", lat, lon, radius_m)
        return "ground"

    nearby.sort(key=lambda x: x[0])
    logger.debug("_find_surface (%.5f, %.5f) ways=%s", lat, lon,
                 [(el["tags"].get("highway"), el["tags"].get("surface")) for _, el in nearby])

    for _, el in nearby:
        if "surface" in el.get("tags", {}):
            result = el["tags"]["surface"]
            logger.info("_find_surface (%.5f, %.5f) surface_tag=%s", lat, lon, result)
            return result

    for _, el in nearby:
        hw = el.get("tags", {}).get("highway")
        if hw in _PAVED_HIGHWAY_TYPES:
            logger.info("_find_surface (%.5f, %.5f) highway=%s → asphalt", lat, lon, hw)
            return "asphalt"

    hw_types = [el.get("tags", {}).get("highway") for _, el in nearby]
    logger.info("_find_surface (%.5f, %.5f) highway=%s → ground", lat, lon, hw_types)
    return "ground"


# Точки трека идут через ~300 м, а осадки в моделях Open-Meteo считаются клетками
# 7–11 км. Температура уточняется по высоте каждой координаты, поэтому группируем
# не крупнее ~1 км (0.01°): осадки не теряются, рельеф по температуре сохраняется,
# а запросов (и расход лимита Open-Meteo) в ~3 раза меньше.
WEATHER_CELL_DEG = 0.01


def _group_by_cell(lat_lon_pairs: list, cell_deg: float = WEATHER_CELL_DEG):
    """Возвращает (представитель каждой ячейки, индекс ячейки для каждой точки).
    Представитель — первая точка трека в ячейке, а не центр ячейки: так высота
    (и поправка температуры) берётся на самом треке."""
    cells, cell_of, index = [], {}, []
    for lat, lon in lat_lon_pairs:
        key = (round(lat / cell_deg), round(lon / cell_deg))
        if key not in cell_of:
            cell_of[key] = len(cells)
            cells.append((lat, lon))
        index.append(cell_of[key])
    return cells, index


# Погода по ячейкам кэшируется на диске: пересекающиеся маршруты и повторный
# /batch в течение нескольких часов не тратят запросы к Open-Meteo.
WEATHER_CACHE_TTL_S = int(os.getenv("WEATHER_CACHE_TTL_MIN", "120")) * 60


def _weather_cache_file(kind: str, lat: float, lon: float, days: int) -> str:
    ix, iy = round(lat / WEATHER_CELL_DEG), round(lon / WEATHER_CELL_DEG)
    return os.path.join(STATIC_CACHE_DIR, "weather", f"{kind}_{days}_{ix}_{iy}.json")


def _cached_by_cell(kind: str, cells: list, days: int, fetch_net) -> list:
    """Данные по ячейкам: свежие из кэша, остальные одним запросом."""
    import time as _time
    out = [None] * len(cells)
    missing = []
    today = datetime.now().strftime("%Y-%m-%d")
    for i, (lat, lon) in enumerate(cells):
        path = _weather_cache_file(kind, lat, lon, days)
        try:
            if _time.time() - os.path.getmtime(path) < WEATHER_CACHE_TTL_S:
                with open(path, encoding="utf-8") as f:
                    cached = json.load(f)
                if cached.get("_day") == today:      # не тянуть вчерашний день через полночь
                    out[i] = cached["data"]
                    continue
        except (OSError, ValueError, KeyError):
            pass
        missing.append(i)
    if missing:
        fresh = fetch_net([cells[i] for i in missing], days)
        for i, d in zip(missing, fresh):
            out[i] = d
            path = _weather_cache_file(kind, *cells[i], days)
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"_day": today, "data": d}, f)
                os.replace(tmp, path)
            except OSError as e:
                logger.warning("weather cache write failed: %s", e)
    logger.info("weather %s: %d ячеек, из кэша %d", kind, len(cells), len(cells) - len(missing))
    return out


def fetch_weather_data_batch(lat_lon_pairs: list, days_back: int = 14) -> list:
    """История погоды для точек; один запрос на ячейку ~1 км (см. WEATHER_CELL_DEG)."""
    cells, index = _group_by_cell(lat_lon_pairs)
    data = _cached_by_cell("archive", cells, days_back, _fetch_weather_data_batch_net)
    return [data[i] for i in index]


def fetch_forecast_batch(lat_lon_pairs: list, days_ahead: int = 16) -> list:
    """Прогноз для точек; один запрос на ячейку ~1 км (см. WEATHER_CELL_DEG)."""
    cells, index = _group_by_cell(lat_lon_pairs)
    data = _cached_by_cell("forecast", cells, days_ahead, _fetch_forecast_batch_net)
    return [data[i] for i in index]


def _fetch_weather_data_batch_net(lat_lon_pairs: list, days_back: int = 14) -> list:
    """
    Open-Meteo archive API: один запрос для всех точек (CSV координаты).
    Возвращает список weather-dict'ов в том же порядке.
    """
    if not lat_lon_pairs:
        return []

    end_date = datetime.now().strftime("%Y-%m-%d")
    start_date = (datetime.now() - timedelta(days=days_back)).strftime("%Y-%m-%d")

    url = "https://archive-api.open-meteo.com/v1/archive"
    params = {
        "latitude": ",".join(str(lat) for lat, lon in lat_lon_pairs),
        "longitude": ",".join(str(lon) for lat, lon in lat_lon_pairs),
        "start_date": start_date,
        "end_date": end_date,
        "daily": ",".join([
            "temperature_2m_mean",
            "temperature_2m_max",
            "rain_sum",
            "snowfall_sum",
            "et0_fao_evapotranspiration",
            "wind_speed_10m_mean",
        ]),
        "timezone": "auto",
    }

    data = _http_get_retry(url, params=params, timeout=60).json()
    return data if isinstance(data, list) else [data]


def _fetch_forecast_batch_net(lat_lon_pairs: list, days_ahead: int = 16) -> list:
    """
    Open-Meteo forecast API: один запрос для всех точек (CSV координаты).
    Возвращает список forecast-dict'ов в том же порядке.
    """
    if not lat_lon_pairs:
        return []

    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": ",".join(str(lat) for lat, lon in lat_lon_pairs),
        "longitude": ",".join(str(lon) for lat, lon in lat_lon_pairs),
        "daily": ",".join([
            "temperature_2m_max",
            "temperature_2m_min",
            "rain_sum",
            "snowfall_sum",
            "et0_fao_evapotranspiration",
            "wind_speed_10m_mean",
        ]),
        "forecast_days": days_ahead,
        "timezone": "auto",
    }

    data = _http_get_retry(url, params=params, timeout=60).json()
    return data if isinstance(data, list) else [data]


# ── Второе мнение: влажность почвы из модели Open-Meteo ──────────────────────
# Модели погоды (ICON/ECMWF/GFS) считают влажность почвы сами, на сетке ~10 км.
# Абсолютные значения у них свои, поэтому сравниваем не м³/м³ с нашим индексом,
# а «насколько сегодня мокро относительно последних 45 дней» — процентиль.
SOIL_REF_CELL_DEG = 0.1


def _percentile_of_last(values: list):
    """Доля предыдущих значений, которые ниже последнего, % (None — мало данных)."""
    vals = [v for v in values if v is not None]
    if len(vals) < 10:
        return None
    last, past = vals[-1], vals[:-1]
    return round(100 * sum(1 for v in past if v < last) / len(past))


def fetch_soil_reference(lat_lon_pairs: list, days_back: int = HISTORY_DAYS,
                         days_ahead: int = 7) -> list:
    """По точкам: {"by_date": {дата: средняя за сутки влажность слоя 1–3 см, м³/м³},
    "today": дата «сегодня» по поясу точки, "soil_t_min_today": мин. t почвы на 6 см
    сегодня} (или None). История — days_back дней, прогноз — days_ahead дней."""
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
        # «сегодня» — по поясу точки (сервер может быть в другом)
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
    """Насколько value мокрее прошлых значений: доля прошлых дней, которые суше, %.
    Единая шкала для нашей модели и Open-Meteo (у них разные абсолютные единицы)."""
    past = [v for v in past if v is not None]
    if value is None or len(past) < 10:
        return None
    return round(100 * sum(1 for v in past if v < value) / len(past))


def om_relative(ref, date: str):
    """Относительная влажность Open-Meteo для точки на дату (сравнение с историей до сегодня)."""
    if not ref:
        return None
    past = [v for k, v in ref["by_date"].items() if k < ref["today"]]
    return relative_wetness(ref["by_date"].get(date), past)


def our_relative(index_history: list, index_value):
    """То же для нашей модели: индекс дня против истории индекса (без сегодня)."""
    if not index_history:
        return None
    return relative_wetness(index_value, index_history[:-1])


def fetch_soil_reference_for(results: list) -> list:
    """Open-Meteo по грунтовым точкам results (тот же порядок); None, если не вышло."""
    try:
        return fetch_soil_reference([(r["lat"], r["lon"]) for r in results])
    except WeatherLimitError:
        return None   # не ради второго мнения тратить последние запросы
    except Exception as e:
        logger.warning("soil reference: %s", e)
        return None


AGREE_PCT = 30   # расхождение моделей больше этого — «не сходится»


def soil_second_opinion(results: list, ref: list = None):
    """Сверка нашего состояния с моделью почвы Open-Meteo по грунтовым точкам на сегодня.
    ref — результат fetch_soil_reference_for(results) (если None — запросит сам).
    Возвращает {"om_pct", "our_pct", "soil_t_min", "agree", "text"} или None."""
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
    Идут ли осадки прямо сейчас или в ближайшие 2 часа (текущий час + 2 следующих).
    Один батч-запрос к Open-Meteo forecast (hourly). Дождь и снег считаем раздельно:
    в precipitation входит и снег, а снег при минусе грунт не размачивает.
    Возвращает (is_raining, rain_mm, is_snowing, snow_cm) — средние по точкам за 3 часа.
    """
    if not lat_lon_pairs:
        return False, 0.0, False, 0.0
    lat_lon_pairs, _ = _group_by_cell(lat_lon_pairs)

    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude":  ",".join(str(lat) for lat, lon in lat_lon_pairs),
        "longitude": ",".join(str(lon) for lat, lon in lat_lon_pairs),
        "hourly":    "rain,showers,snowfall",
        "past_days": 1,       # сервер и маршрут могут быть в разных поясах — текущий час точно найдётся
        "forecast_days": 2,
        "timezone":  "auto",
    }

    try:
        data = _http_get_retry(url, params=params, timeout=30).json()
        if not isinstance(data, list):
            data = [data]

        now_utc = datetime.utcnow()
        total_rain = total_snow = 0.0
        valid_points = 0

        for point_data in data:
            hourly = point_data.get("hourly", {})
            times = hourly.get("time", [])
            # время в ответе — местное для точки; текущий час считаем по её смещению от UTC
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
        logger.info("check_current_rain: rain %.2f mm, snow %.2f cm (3h) across %d points",
                    rain, snow, valid_points)
        return rain >= threshold_mm, rain, snow >= snow_threshold_cm, snow

    except WeatherLimitError:
        raise
    except Exception as e:
        logger.warning("check_current_rain_batch error: %s", e)
        return False, 0.0, False, 0.0


def fetch_surface_type(lat: float, lon: float) -> str:
    """
    Тип покрытия OSM для точки.
    Возвращает OSM surface tag, 'asphalt' для дорожных highway без surface тега,
    'ground' если данных нет, 'error' если Overpass недоступен.
    """
    query = (
        f"[out:json][timeout:10];"
        f"way(around:30,{lat},{lon})"
        f"[highway];"
        f"out tags;"
    )
    # Ждём доступного слота перед запросом
    if not _overpass_wait_for_slot():
        logger.warning("surface_type: Overpass no slot available at (%.5f, %.5f) → error", lat, lon)
        return "error"
    for attempt in range(3):
        try:
            resp = _overpass_post(query, timeout=12)
        except Exception as e:
            logger.warning("surface_type exception at (%.5f, %.5f): %s", lat, lon, e)
            return "error"

        if resp.status_code == 429:
            # Слот пропал между проверкой и запросом — ждём и делаем ещё одну попытку
            logger.warning("surface_type: unexpected 429 at (%.5f, %.5f), waiting for slot...", lat, lon)
            if not _overpass_wait_for_slot():
                return "error"
            continue  # повтор с тем же слотом

        if resp.status_code in (502, 503, 504):
            # Сервер перегружен — короткая пауза и повтор
            wait = 5 * (attempt + 1)
            logger.warning("surface_type OSM HTTP %s at (%.5f, %.5f), retry in %ds (attempt %d/3)",
                           resp.status_code, lat, lon, wait, attempt + 1)
            time.sleep(wait)
            continue

        if resp.status_code != 200:
            logger.warning("surface_type OSM HTTP %s at (%.5f, %.5f) → error", resp.status_code, lat, lon)
            return "error"
        elements = resp.json().get("elements", [])
        if not elements:
            logger.debug("surface_type no ways at (%.5f, %.5f) → ground", lat, lon)
            return "ground"
        logger.debug("surface_type (%.5f, %.5f) ways=%s", lat, lon,
                     [(el["tags"].get("highway"), el["tags"].get("surface")) for el in elements])
        for el in elements:
            if "surface" in el.get("tags", {}):
                result = el["tags"]["surface"]
                logger.info("surface_type (%.5f, %.5f) surface_tag=%s", lat, lon, result)
                return result
        for el in elements:
            hw = el.get("tags", {}).get("highway")
            if hw in _PAVED_HIGHWAY_TYPES:
                logger.info("surface_type (%.5f, %.5f) no surface tag, highway=%s → asphalt", lat, lon, hw)
                return "asphalt"
        hw_types = [el.get("tags", {}).get("highway") for el in elements]
        logger.info("surface_type (%.5f, %.5f) highway=%s, no surface tag → ground", lat, lon, hw_types)
        return "ground"
    logger.warning("surface_type all retries failed at (%.5f, %.5f) → error", lat, lon)
    return "error"


def apply_surface_modifiers(soil_params: dict, surface: str,
                            is_forest: bool = False,
                            slope_deg: float = 0.0,
                            aspect_deg: float = None,
                            terrain_slope_deg: float = None,
                            clay_pct: float = None) -> dict:
    """
    Возвращает копию soil_params, скорректированную под тип покрытия,
    растительный полог, уклон и аспект склона.

    is_forest — точка находится в лесу (OSM natural=wood / landuse=forest).
    Источники: Horton (1919), Zinke (1967), Oke (1987):
      - desorptivity ×0.5:  Stage 2 под пологом сохнет вдвое медленнее
      - eto_factor (лес) = 0.35: 65% инсоляции блокируется кронами
      - rain_factor = 0.80: 20% осадков перехватывается

    slope_deg — угол уклона трейла в градусах.
    Крутой склон дренирует быстрее → ёмкость ниже:
      slope_drainage = 1 + sin(slope) × 1.5
    slope_deg=15° → /1.39, slope_deg=30° → /1.75

    aspect_deg — аспект склона, градусы от севера по часовой стрелке (из DEM).
    None = плоский рельеф или аспект неизвестен → нейтральные коэффициенты.

    Формулы аспект-коэффициентов (непрерывные косинусные, без бинарных порогов):

      eto_aspect   = 1.0 − 0.4 × cos(aspect_rad)
        N (0°)  → 0.60  (меньше прямого солнца)
        S (180°)→ 1.40  → обрезаем до 1.25 (реальное превышение над горизонтальным ETO)
        E/W     → 1.00

      degree_day = 3.0 − 1.5 × cos(aspect_rad)
        N (0°)  → 1.50 мм/°С/день  (снег тает медленнее)
        S (180°)→ 4.50 → обрезаем до 4.00
        E/W     → 3.00
        Источник: Rango & Martinec (1995)

    terrain_slope_deg — уклон рельефа из DEM (возвращается fetch_aspect_batch вместе с
    аспектом). Используется как вес аспект-коэффициентов вместо along-track slope_deg,
    потому что трек может идти по горизонтальному контуру (slope_deg=0°) при явном
    аспекте склона — в таком случае along-track slope подавлял бы эффект аспекта.
    Если terrain_slope_deg не задан — фолбэк на slope_deg.
    """
    mods = SURFACE_SOIL_MODIFIERS.get(surface, {"capacity_mult": 1.0, "desorptivity_mult": 1.0, "snow_factor": 1.0})

    # Уклон → дренаж → ёмкость (вдоль трека, из GPX)
    slope_drainage = 1.0 + math.sin(math.radians(max(0.0, slope_deg))) * 1.5

    # Для аспект-веса используем terrain_slope_deg (DEM) если доступен,
    # иначе along-track slope_deg (GPX)
    weight_slope = terrain_slope_deg if terrain_slope_deg is not None else slope_deg

    # Аспект-коэффициенты (непрерывная косинусная формула)
    if aspect_deg is not None:
        # Плавное затухание на равнине: DEM slope=0° → weight=0, slope≥5° → weight=1
        aspect_weight = min(1.0, weight_slope / 5.0)
        cos_a         = math.cos(math.radians(aspect_deg))
        eto_aspect    = 1.0 + aspect_weight * (-0.4 * cos_a)   # 0.6 .. 1.4
        ddf_aspect    = 3.0 + aspect_weight * (-1.5 * cos_a)   # 1.5 .. 4.5
        eto_aspect    = min(1.25, max(0.60, eto_aspect))
        ddf_aspect    = min(4.00, max(1.50, ddf_aspect))
    else:
        eto_aspect = 1.0
        ddf_aspect = 3.0

    # Лесной полог
    if is_forest:
        eto_forest   = 0.35
        rain_factor  = 0.80
        desorpt_mult = 0.5
    else:
        eto_forest   = 1.0
        rain_factor  = 1.0
        desorpt_mult = 1.0

    # Нижний лимит eto_factor: даже в самых неблагоприятных условиях
    # (плотный полог + северный склон) испарение не обнуляется полностью
    combined_eto = max(0.15, eto_forest * eto_aspect)

    result = {
        **soil_params,
        "capacity":          soil_params["capacity"]     * mods["capacity_mult"] / slope_drainage,
        "desorptivity":      soil_params["desorptivity"] * mods["desorptivity_mult"] * desorpt_mult,
        "snow_factor":       mods.get("snow_factor", 1.0),
        "eto_factor":        combined_eto,   # лес × аспект, ≥ 0.15
        "rain_factor":       rain_factor,
        "degree_day_factor": ddf_aspect,
        "is_forest":         is_forest,
    }

    return apply_texture(result, clay_pct)


def _point_in_polygon(lat: float, lon: float, nodes: list) -> bool:
    """
    Ray-casting алгоритм проверки точки в полигоне.
    nodes — список {'lat': ..., 'lon': ...} из геометрии OSM way.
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
    ОДИН Overpass-запрос для всех точек: поверхности (highway around:30) +
    лесной полог (natural=wood / landuse=forest по bbox маршрута).

    Возвращает (surfaces: List[str], forest_flags: List[bool]) в том же порядке.

    Объединение двух запросов в один снижает нагрузку на Overpass вдвое —
    критично для /batch где 6 маршрутов × 2 запроса = 12 вызовов → rate limit.
    С объединённым запросом: 6 вызовов → вписываемся в лимит.
    """
    if not lat_lon_pairs:
        return [], []

    lats = [lat for lat, lon in lat_lon_pairs]
    lons = [lon for lat, lon in lat_lon_pairs]
    bbox = f"{min(lats)-0.01},{min(lons)-0.01},{max(lats)+0.01},{max(lons)+0.01}"

    # Секция highway: around:30 для каждой точки (как в fetch_surface_types_batch)
    highway_clauses = "".join(
        f"way(around:30,{lat},{lon})[highway];"
        for lat, lon in lat_lon_pairs
    )

    # Объединённый запрос:
    # .hways — highway ways для определения поверхности
    # .forest_rels — лесные relation (крупные массивы через relations)
    # .fways — forest ways (прямые + member ways из relations)
    # Финальный union выдаёт оба набора в одном ответе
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
        return ["error"] * len(lat_lon_pairs), [False] * len(lat_lon_pairs)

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
                return ["error"] * len(lat_lon_pairs), [False] * len(lat_lon_pairs)
            continue
        if resp.status_code in (502, 503, 504):
            delay = min(5 * (attempt + 1), 60)
            logger.warning("fetch_surface_and_forest_batch HTTP %s, retry in %ds", resp.status_code, delay)
            time.sleep(delay)
            continue
        if resp.status_code != 200:
            logger.warning("fetch_surface_and_forest_batch HTTP %s → error/False", resp.status_code)
            return ["error"] * len(lat_lon_pairs), [False] * len(lat_lon_pairs)

        elements = resp.json().get("elements", [])
        break

    if elements is None:
        return ["error"] * len(lat_lon_pairs), [False] * len(lat_lon_pairs)

    # Разделяем по наличию тега highway
    highway_elements = [el for el in elements if "highway" in el.get("tags", {})]
    forest_elements  = [el for el in elements if "highway" not in el.get("tags", {})]

    # Поверхности: используем уже существующую логику _find_surface_for_point
    surfaces = [
        _find_surface_for_point(lat, lon, highway_elements, radius_m=30)
        for lat, lon in lat_lon_pairs
    ]

    # Лесной полог: полигоны из forest_elements (минимум 3 узла)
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

    return surfaces, forest_flags


def fetch_forest_flags_batch(lat_lon_pairs: list) -> list:
    """
    Проверяет наличие лесного полога (OSM natural=wood / landuse=forest)
    для каждой точки маршрута. Один батч-запрос по bbox всего маршрута.

    Возвращает список bool в том же порядке, что и входные точки.
    При ошибке Overpass возвращает all-False (без лесных модификаторов),
    что не ломает симуляцию.
    """
    if not lat_lon_pairs:
        return []

    lats = [lat for lat, lon in lat_lon_pairs]
    lons = [lon for lat, lon in lat_lon_pairs]
    # bbox с небольшим отступом для захвата граничных полигонов
    bbox = f"{min(lats)-0.01},{min(lons)-0.01},{max(lats)+0.01},{max(lons)+0.01}"

    # Запрашиваем:
    # 1. Напрямую tagged ways (небольшие лесополосы, городские леса)
    # 2. Relations — крупные лесные массивы (Россия, Скандинавия, Беларусь)
    #    → рекурсивно разворачиваем в member ways для получения геометрии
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

        elements = resp.json().get("elements", [])
        break

    if elements is None:
        return [False] * len(lat_lon_pairs)

    # Собираем замкнутые полигоны из way-элементов (минимум 3 узла)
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
    Вычисляет угол уклона (градусы) для каждой точки из sampled_points
    по профилю высот трека в окне ±500м вдоль пути.

    all_gpx_points — [(lat, lon, elev), ...]
    sampled_points — [(lat, lon, elev, dist_km), ...]
    Возвращает [slope_deg, ...] в том же порядке.

    Используется как входной параметр для apply_surface_modifiers:
    крутой склон → быстрый дренаж → меньшая эффективная ёмкость.
    """
    if not all_gpx_points or not sampled_points:
        return [0.0] * len(sampled_points)

    # Строим кумулятивные расстояния по полному треку
    cum_dists = [0.0]
    for i in range(1, len(all_gpx_points)):
        d = haversine_distance(
            all_gpx_points[i-1][0], all_gpx_points[i-1][1],
            all_gpx_points[i][0],   all_gpx_points[i][1],
        )
        cum_dists.append(cum_dists[-1] + d)

    slopes = []
    for _, _, _, s_dist_km in sampled_points:
        # Собираем точки трека в окне ±0.5 км от текущей позиции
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

        # Суммарный абсолютный набор высоты на окне (не чистый перепад)
        total_elev_change = sum(abs(elevs[k+1] - elevs[k]) for k in range(len(elevs) - 1))
        slope_ratio = total_elev_change / (total_dist_km * 1000.0)  # м/м
        slope_angle = math.degrees(math.atan(slope_ratio))
        slopes.append(round(slope_angle, 1))

    return slopes


# Open-Meteo Elevation API (Copernicus DEM GLO-90, без ключа, до 100 точек за запрос).
# Раньше использовался api.open-elevation.com, но он регулярно отвечал 429 и зависал.
ELEVATION_URL = "https://api.open-meteo.com/v1/elevation"
ELEVATION_CHUNK = 100


def _fetch_aspect_batch_net(lat_lon_pairs: list) -> list:
    """
    Вычисляет аспект и уклон рельефа (не трека) для каждой точки по DEM 90м
    через Open-Meteo Elevation API (бесплатно, без ключа).

    Для каждой точки запрашивает 3 высоты: center, north +100м, east +100м.
    LON_OFFSET корректируется по широте: lon_offset = lat_offset / cos(lat),
    чтобы оба смещения были физически ~100м независимо от широты.

    Из градиента высот:
      dz/dy = (elev_N − elev_C) / 100   [м/м, направление север]
      dz/dx = (elev_E − elev_C) / 100   [м/м, направление восток]
      aspect         = atan2(−dz/dx, −dz/dy) mod 360   [°, направление «вниз»]
      terrain_slope  = degrees(atan(sqrt(dz_dy²+dz_dx²)))  [°, крутизна рельефа]

    Возвращает List[Optional[Tuple[float, float]]]:
      (aspect_deg, terrain_slope_deg) — или None для плоского/недоступного рельефа.

    terrain_slope_deg используется в apply_surface_modifiers как weight для
    аспект-коэффициентов (вместо GPX along-track slope, который равен 0 при
    траверсе горизонтального контура).

    При ошибке API — all-None (→ нейтральные коэффициенты, не ломает симуляцию).
    """
    if not lat_lon_pairs:
        return []

    LAT_OFFSET = 0.0009   # ≈ 100м по широте (константа)

    locations = []
    for lat, lon in lat_lon_pairs:
        # LON_OFFSET пересчитывается для каждой точки под фактическую широту
        lon_offset = LAT_OFFSET / max(0.01, math.cos(math.radians(lat)))
        locations.append({"latitude": lat,              "longitude": lon})
        locations.append({"latitude": lat + LAT_OFFSET, "longitude": lon})
        locations.append({"latitude": lat,              "longitude": lon + lon_offset})

    raw = []
    try:
        for i in range(0, len(locations), ELEVATION_CHUNK):
            chunk = locations[i:i + ELEVATION_CHUNK]
            params = {
                "latitude":  ",".join(f"{loc['latitude']:.6f}" for loc in chunk),
                "longitude": ",".join(f"{loc['longitude']:.6f}" for loc in chunk),
            }
            resp = _http_get_retry(ELEVATION_URL, params=params, timeout=30, max_retries=4)
            raw.extend({"elevation": e} for e in resp.json().get("elevation", []))
    except Exception as e:
        logger.warning("fetch_aspect_batch: все попытки провалились: %s", e)
        return [None] * len(lat_lon_pairs)

    if len(raw) != len(locations):
        logger.warning("fetch_aspect_batch: ожидали %d результатов, получили %d",
                       len(locations), len(raw))
        return [None] * len(lat_lon_pairs)

    results = []
    for i, (lat, lon) in enumerate(lat_lon_pairs):
        ec = raw[i * 3]["elevation"]
        en = raw[i * 3 + 1]["elevation"]
        ee = raw[i * 3 + 2]["elevation"]

        if ec is None or en is None or ee is None:
            results.append(None)
            continue

        # Смещение по долготе подобрано так, чтобы физически было те же ~100 м
        # (lon_offset × 111320 × cos(lat)); раньше здесь забывали cos(lat) и
        # завышали расстояние на ~35% на широте Грузии.
        horiz_m    = 100.0

        dz_dy = (en - ec) / 100.0         # м/м на север (100м фиксировано)
        dz_dx = (ee - ec) / horiz_m       # м/м на восток (реальное расстояние)

        gradient_mag = math.sqrt(dz_dy ** 2 + dz_dx ** 2)

        if gradient_mag < 1e-4:
            results.append(None)   # плоский рельеф
            continue

        aspect        = math.degrees(math.atan2(-dz_dx, -dz_dy)) % 360
        terrain_slope = math.degrees(math.atan(gradient_mag))
        results.append((round(aspect, 1), round(terrain_slope, 1)))

    n_valid = sum(1 for r in results if r is not None)
    logger.info("fetch_aspect_batch: %d/%d valid (aspect, slope)", n_valid, len(lat_lon_pairs))
    return results


# ─────────────────────────── Кэш статических данных ───────────────────────────
# Покрытие, лес и рельеф вдоль маршрута почти не меняются, а Overpass и
# Open-Elevation регулярно лежат. Успешные ответы кладём на диск по хэшу точек.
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
    """Покрытия + лесной полог с дисковым кэшем (см. _fetch_surface_and_forest_batch_net)."""
    cached = _static_cache_get("osm", lat_lon_pairs)
    if cached is not None:
        logger.info("fetch_surface_and_forest_batch: cache hit (%d points)", len(lat_lon_pairs))
        return cached["surfaces"], cached["forest"]

    surfaces, forest = _fetch_surface_and_forest_batch_net(lat_lon_pairs)
    if surfaces and all(s == "error" for s in surfaces):
        # Overpass недоступен — лучше устаревшие данные, чем никаких
        stale = _static_cache_get("osm", lat_lon_pairs, allow_stale=True)
        if stale is not None:
            logger.warning("fetch_surface_and_forest_batch: Overpass недоступен, берём устаревший кэш")
            return stale["surfaces"], stale["forest"]
    elif surfaces:
        _static_cache_put("osm", lat_lon_pairs, {"surfaces": surfaces, "forest": forest})
    return surfaces, forest


def fetch_aspect_batch(lat_lon_pairs: list) -> list:
    """Аспект и уклон рельефа с дисковым кэшем (см. _fetch_aspect_batch_net)."""
    cached = _static_cache_get("dem", lat_lon_pairs, allow_stale=True)  # рельеф не меняется
    if cached is not None:
        logger.info("fetch_aspect_batch: cache hit (%d points)", len(lat_lon_pairs))
        return [tuple(r) if r is not None else None for r in cached]

    try:
        results = _fetch_aspect_batch_net(lat_lon_pairs)
    except Exception as e:  # например, не-JSON ответ сервиса
        logger.warning("fetch_aspect_batch: %s", e)
        return [None] * len(lat_lon_pairs)
    if any(r is not None for r in results):
        _static_cache_put("dem", lat_lon_pairs, results)
    return results


def fetch_clay_batch(lat_lon_pairs: list) -> list:
    """Доля глины, % (SoilGrids), с дисковым кэшем навсегда: почва не меняется.
    При сбое — список None (модель возьмёт суглинок по умолчанию)."""
    cached = _static_cache_get("clay", lat_lon_pairs, allow_stale=True)
    if cached is not None:
        return cached
    try:
        from soilgrids import fetch_clay_batch as _net
        clay = _net(lat_lon_pairs)
    except Exception as e:
        logger.warning("fetch_clay_batch: SoilGrids недоступен: %s", e)
        return [None] * len(lat_lon_pairs)
    if any(c is not None for c in clay):
        _static_cache_put("clay", lat_lon_pairs, clay)
    return clay


def get_status(moisture, capacity):
    """Возвращает статус и ключ"""
    pct = moisture / capacity
    for threshold, label, key in STATUS_THRESHOLDS:
        if pct < threshold:
            return label, key
    return STATUS_THRESHOLDS[-1][1], STATUS_THRESHOLDS[-1][2]


def analyze_trail(gpx_file, sample_km=5.0, verbose=True):
    """
    Анализ всего трейла:
    1. Парсим GPX
    2. Сэмплируем точки каждые N км
    3. Для каждой точки получаем погоду и считаем влажность
    4. Агрегируем результаты
    """
    if verbose:
        print(f"📂 Загружаю GPX: {gpx_file}")
    
    points = parse_gpx(gpx_file)
    if not points:
        raise Exception("GPX файл пустой или не содержит точек")
    
    total_distance = 0
    for i in range(1, len(points)):
        total_distance += haversine_distance(
            points[i-1][0], points[i-1][1],
            points[i][0], points[i][1]
        )
    
    if verbose:
        print(f"   Точек в треке: {len(points)}")
        print(f"   Длина трека: {total_distance:.1f} км")
    
    sampled = sample_points_by_distance(points, sample_km)
    if verbose:
        print(f"   Точек для анализа: {len(sampled)} (каждые {sample_km} км)")
        print()

    lat_lon_pairs = [(lat, lon) for lat, lon, elev, dist_km in sampled]

    if verbose:
        print(f"   Запрашиваю покрытия и лесной полог для {len(sampled)} точек (batch Overpass)...")
    surfaces, forest_flags = fetch_surface_and_forest_batch(lat_lon_pairs)

    if verbose:
        print(f"   Запрашиваю аспект склонов (SRTM DEM)...")
    aspect_results = fetch_aspect_batch(lat_lon_pairs)
    clay = fetch_clay_batch(lat_lon_pairs)

    if verbose:
        print(f"   Запрашиваю погоду для {len(sampled)} точек (batch Open-Meteo)...")
    weather_batch = fetch_weather_data_batch(lat_lon_pairs, days_back=HISTORY_DAYS)

    # Уклон из GPX-профиля
    slope_degs = compute_slopes_for_sampled(points, sampled)

    if verbose:
        print()

    # Анализ каждой точки (чистые вычисления, без сетевых вызовов)
    results = []
    for idx, (lat, lon, elev, dist_km) in enumerate(sampled):
        if verbose:
            print(f"   [{idx+1}/{len(sampled)}] км {dist_km:.1f}: ({lat:.4f}, {lon:.4f})...", end=" ", flush=True)

        try:
            surface   = surfaces[idx]
            weather   = weather_batch[idx]
            if weather is None:
                raise Exception("нет данных погоды")
            is_forest  = forest_flags[idx]  if idx < len(forest_flags)  else False
            slope_deg  = slope_degs[idx]    if idx < len(slope_degs)    else 0.0
            dem        = aspect_results[idx] if idx < len(aspect_results) else None
            aspect_deg, terrain_slope_deg = dem if dem is not None else (None, None)

            soil_params = apply_surface_modifiers(
                SOIL_PARAMS, surface,
                is_forest=is_forest,
                slope_deg=slope_deg,
                aspect_deg=aspect_deg,
                terrain_slope_deg=terrain_slope_deg,
                clay_pct=clay[idx] if idx < len(clay) else None,
            )
            state = simulate_moisture(weather, soil_params)
            status_label, status_key = state["status_label"], state["status_key"]

            results.append({
                "lat": lat, "lon": lon, "elevation": elev,
                "distance_km": dist_km,
                "surface":     surface,
                "is_forest":   is_forest,
                "slope_deg":   slope_deg,
                "aspect_deg":  aspect_deg,
                "moisture":    state["moisture"],
                "capacity":    state["capacity"],
                "wet_index":   state["wet_index"],
                "snow_cover":  state["snow_cover"],
                "stage2_days": state["stage2_days"],
                "last_date":   state["last_date"],
                "frost":       state["frost"],
                "clay_pct":    soil_params["clay_pct"] if soil_params["clay_known"] else None,
                "soil_params": soil_params,
                "status_label": status_label,
                "status_key":   status_key,
            })

            if verbose:
                print(f"{status_label} ({state['moisture']:.1f}мм)")

        except Exception as e:
            if verbose:
                print(f"⚠️ Ошибка: {e}")
            results.append({
                "lat": lat, "lon": lon, "elevation": elev, "distance_km": dist_km,
                "error": str(e)
            })
    
    return results, total_distance


def aggregate_status(results):
    """Агрегируем статусы в проценты"""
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
    Прогноз когда трейл станет сухим.
    Используем все non-paved точки — те же что для текущего статуса.
    """
    valid = [r for r in results if "moisture" in r]
    if not valid:
        return None

    forecast_points = valid
    
    if verbose:
        print(f"\n🔮 Прогноз высыхания по {len(forecast_points)} точкам...")
    
    all_forecasts = []

    # Батч-запрос прогноза для всех точек — один вызов API вместо N
    lat_lon_pairs = [(p["lat"], p["lon"]) for p in forecast_points]
    try:
        forecasts_data = fetch_forecast_batch(lat_lon_pairs, days_ahead=16)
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
            # Те же параметры, что использовались для текущего состояния —
            # иначе прогноз «прыгает» на стыке сегодня → завтра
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
    
    # Собираем по датам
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
    
    # Когда 80% станет "сухо" или "влажно" (можно катать)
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
        # Состояние каждой точки по дням:
        # [(point_dict, {date: (status_key, индекс влажности %, фаза мерзлоты)}), ...]
        "per_point": [
            (f["point"], {d["date"]: (index_status(d["index"])[1],
                                      round(100 * d["index"]),
                                      d.get("phase"))
                          for d in f["forecast"]})
            for f in all_forecasts
        ],
        "rideable_date": rideable_date,  # 80% сухо+влажно
        "dry_date": dry_date,             # 80% сухо
    }


def get_trail_verdict(dry_pct, wet_pct, mud_pct, swamp_pct):
    """
    Вердикт по трейлу на основе распределения статусов.
    4 уровня:
    - МОЖНО: >= 70% сухо
    - СКОРЕЕ МОЖНО: >= 50% сухо ИЛИ (сухо+влажно >= 80% И сухо >= 30%)
    - СКОРЕЕ НЕЛЬЗЯ: сухо+влажно >= 50% но не дотягивает до "скорее можно"
    - НЕЛЬЗЯ: грязь+месиво > 50%
    """
    good = dry_pct
    ok = dry_pct + wet_pct

    if good >= 70:
        return "✅ МОЖНО", 4
    elif good >= 50 or (ok >= 80 and good >= 30):
        return "🟢 СКОРЕЕ МОЖНО", 3
    elif ok >= 50:
        return "🟠 СКОРЕЕ НЕЛЬЗЯ", 2
    else:
        return "🔴 НЕЛЬЗЯ", 1


def print_summary(results, total_distance, forecast_info):
    """Печатаем красивый итог"""
    
    print(f"\n{'='*60}")
    print(f"📊 ИТОГО ПО ТРЕЙЛУ ({total_distance:.1f} км)")
    print(f"{'='*60}")
    
    agg = aggregate_status(results)
    
    # Красивые полоски
    bar_width = 40
    for key in ["dry", "wet", "mud", "swamp"]:
        if key in agg:
            info = agg[key]
            filled = int(info["percent"] / 100 * bar_width)
            bar = "█" * filled + "░" * (bar_width - filled)
            print(f"{info['label']:<12} {bar} {info['percent']:>5.1f}%")
    
    # Вердикт
    print(f"\n{'─'*60}")
    
    dry_pct = agg.get("dry", {}).get("percent", 0)
    wet_pct = agg.get("wet", {}).get("percent", 0)
    mud_pct = agg.get("mud", {}).get("percent", 0)
    swamp_pct = agg.get("swamp", {}).get("percent", 0)
    
    verdict, _ = get_trail_verdict(dry_pct, wet_pct, mud_pct, swamp_pct)
    print(f"🎯 {verdict}")
    
    # Прогноз
    if forecast_info:
        print(f"\n{'─'*60}")
        print(f"🔮 ПРОГНОЗ (на основе {forecast_info['num_points']} точек):")
        
        # Показываем таблицу прогноза с вердиктами
        print(f"\n{'Дата':<12} {'Сухо':>6} {'Влажно':>7} {'Грязь':>6} {'Месиво':>7}  {'Вердикт':<20}")
        print("-" * 70)
        
        for ds in forecast_info["daily_stats"][:12]:  # первые 12 дней
            date_short = ds["date"][5:]  # убираем год
            v, _ = get_trail_verdict(ds["dry_pct"], ds["wet_pct"], ds["mud_pct"], ds["swamp_pct"])
            print(f"{date_short:<12} {ds['dry_pct']:>5.0f}% {ds['wet_pct']:>6.0f}% "
                  f"{ds['mud_pct']:>5.0f}% {ds['swamp_pct']:>6.0f}%  {v:<20}")
        
        print()
        
        # Находим даты переходов между статусами
        prev_verdict = None
        transitions = []
        for ds in forecast_info["daily_stats"]:
            v, level = get_trail_verdict(ds["dry_pct"], ds["wet_pct"], ds["mud_pct"], ds["swamp_pct"])
            if v != prev_verdict:
                transitions.append((ds["date"], v, level))
                prev_verdict = v
        
        # Сортируем по уровню статуса и показываем первое вхождение каждого
        seen_levels = set()
        sorted_transitions = []
        for date_str, v, level in transitions:
            if level not in seen_levels:
                sorted_transitions.append((date_str, v, level))
                seen_levels.add(level)
        
        # Сортируем по уровню (1=нельзя, 2=скорее нельзя, 3=скорее можно, 4=можно)
        sorted_transitions.sort(key=lambda x: x[2])
        
        today = datetime.now().date()
        for date_str, v, level in sorted_transitions:
            dt = datetime.strptime(date_str, "%Y-%m-%d").date()
            days_until = (dt - today).days
            if days_until >= 0:
                print(f"{v}: {date_str} (через {days_until} дн)")
            else:
                print(f"{v}: сейчас")
    
    print(f"{'='*60}\n")


def main():
    parser = argparse.ArgumentParser(description='Trail Moisture v4 — GPX анализ')
    parser.add_argument('--gpx', type=str, required=True, help='Путь к GPX файлу')
    parser.add_argument('--sample-km', type=float, default=5.0,
                        help='Интервал сэмплирования в км (по умолчанию 5)')
    parser.add_argument('--no-forecast', action='store_true', help='Не делать прогноз')
    args = parser.parse_args()
    
    print(f"\n{'='*60}")
    print(f"🚵 TRAIL MOISTURE INDEX v4 (GPX Analysis)")
    print(f"📅 {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print(f"{'='*60}\n")
    
    # Анализ трейла
    results, total_distance = analyze_trail(
        args.gpx,
        sample_km=args.sample_km,
        verbose=True
    )

    # Прогноз
    forecast_info = None
    if not args.no_forecast:
        forecast_info = forecast_trail_drying(results, verbose=True)

    # Итог
    print_summary(results, total_distance, forecast_info)


if __name__ == "__main__":
    main()
