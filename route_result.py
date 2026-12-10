"""
Результат расчёта маршрута: структуры данных, вердикт по доле грязи,
грязные участки и тренд их просыхания. Используется pipeline и analysis_store.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

BAD_STATUSES = {"mud", "swamp"}


# ─────────────────────────────── Вердикт ─────────────────────────────────────

@dataclass
class ForecastRow:
    """Single row in the forecast section."""
    level:    int   # 1 = can't ride … 4 = can ride
    label:    str   # "НЕЛЬЗЯ", "СКОРЕЕ МОЖНО", …
    date_str: str   # "сегодня"  or  "12.03 (через 8 дней)"


@dataclass
class RouteCardData:
    route_name:      str
    length_km:       float          # kilometres, e.g. 23.4
    condition_index: int            # 0 (perfectly dry) → 100 (fully swamped)
    verdict_text:    str            # "НЕЛЬЗЯ" / "СКОРЕЕ НЕЛЬЗЯ" / "СКОРЕЕ МОЖНО" / "МОЖНО"
    verdict_level:   int            # 1 – 4
    dry_pct:         float = 0.0   # status distribution, %
    wet_pct:         float = 0.0
    mud_pct:         float = 0.0
    swamp_pct:       float = 0.0
    forecast_rows:   List[ForecastRow] = field(default_factory=list)
    points_sampled:  int   = 0     # total sampled checkpoints
    points_analyzed: int   = 0     # after skipping paved ones
    rain_now:        bool  = False  # идёт дождь прямо сейчас — скрыть шкалу/состояние
    map_data:        Optional[object] = None  # RouteMapData: трек и состояние по дням


def compute_condition_index(
    dry_pct: float,
    wet_pct: float,
    mud_pct: float,
    swamp_pct: float,
) -> int:
    """
    Доля грязи и месива от длины грунтовки, 0–100 %.
    Контрольные точки стоят равномерно, асфальт в знаменатель не входит:
    10 км грязи на 100 км грунтовки — 10 %, 3 км грязи на 3 км — 100 %.
    «Влажно» не учитываем: пачкается, но едется.
    """
    return min(100, max(0, round(mud_pct + swamp_pct)))


# Пороги вердикта по доле грязи, %. Меняются через env без перезапуска:
# MUD_CAN_RIDE, MUD_PROBABLY_CAN, MUD_PROBABLY_CANNOT
def verdict_from_ci(ci: int) -> tuple:
    """
    Вердикт по доле грязи. Возвращает (emoji_text, level), level 1 (нельзя) … 4 (можно).
    Пороги — стартовые, подбираются по реальным поездкам.
    """
    can      = int(os.getenv("MUD_CAN_RIDE",        "10"))
    prob_can = int(os.getenv("MUD_PROBABLY_CAN",    "25"))
    prob_no  = int(os.getenv("MUD_PROBABLY_CANNOT", "45"))
    if ci <= can:       return "✅ МОЖНО",          4
    if ci <= prob_can:  return "🟢 СКОРЕЕ МОЖНО",   3
    if ci <= prob_no:   return "🟠 СКОРЕЕ НЕЛЬЗЯ",  2
    return                     "🔴 НЕЛЬЗЯ",          1


# ─────────────────────────────── Трек по дням ────────────────────────────────

@dataclass
class RouteMapData:
    track:   List[Tuple[float, float]]          # все точки GPX (lat, lon)
    points:  List[Tuple[float, str]]            # (dist_km, status_key) контрольных точек
    step_km: float = 0.3                        # шаг контрольных точек
    days:    List["MapDay"] = field(default_factory=list)  # сегодня + прогноз
    info:    List[dict] = field(default_factory=list)      # по точкам: покрытие, лес, влажность
    second_opinion: Optional[dict] = None                  # сверка с Open-Meteo (на сегодня)
    rain_now: bool = False                                 # дождь в момент анализа
    snow_now: bool = False                                 # снег (без дождя) в момент анализа

    def for_day(self, day: "MapDay") -> "RouteMapData":
        """Те же трек и точки, но статусы на выбранный день."""
        return RouteMapData(self.track, [(d, st) for (d, _), st in zip(self.points, day.statuses)],
                            self.step_km)


@dataclass
class MapDay:
    """Состояние трека на один день — для переключения карты по дням."""
    date:     str                 # ISO, "2026-12-12"
    label:    str                 # "сегодня", "завтра", "сб 12.12"
    level:    int                 # вердикт 0 (дождь) … 4 (можно)
    statuses: List[str]           # статус каждой контрольной точки (по порядку)
    rain_mm:  float = 0.0         # средние осадки по маршруту за день
    moisture: List[Optional[int]] = field(default_factory=list)  # индекс влажности, % (None — асфальт/нет данных)
    phases:   List[Optional[str]] = field(default_factory=list)  # мерзлота: None | "frozen" | "thaw"
    # «мокрее, чем X% дней за 45 дн.» по точкам — общая шкала для сравнения моделей
    our_rel:  List[Optional[int]] = field(default_factory=list)  # наша модель
    om_rel:   List[Optional[int]] = field(default_factory=list)  # Open-Meteo (сетка ~10 км)


# ─────────────────────────────── Грязные участки ─────────────────────────────

# Нижняя граница «грязи» в % от ёмкости слоя (см. STATUS_THRESHOLDS в модели)
MUD_FROM_PCT = 45


@dataclass
class StretchTrend:
    moisture_pct: Optional[int]   # средняя влажность участка в выбранный день
    dry_by: Optional[str]         # первый следующий день, когда участок станет суше «грязи»


def stretch_trend(data: "RouteMapData", day_idx: int, st: Stretch) -> StretchTrend:
    """Средняя влажность точек участка (все проходы туда-обратно) в выбранный день
    и первый следующий день, когда она опустится ниже границы «грязи»."""
    spans = [(p.start_km, p.end_km) for p in [st] + st.repeats]
    members = [i for i, (d, _) in enumerate(data.points)
               if any(a <= d <= b for a, b in spans)]

    def avg(day):
        # Мёрзлые точки «сухие» только пока мороз — это не подсыхание
        vals = [day.moisture[i] for i in members
                if i < len(day.moisture) and day.moisture[i] is not None
                and not (i < len(day.phases) and day.phases[i] == "frozen")]
        return round(sum(vals) / len(vals)) if vals else None

    now = avg(data.days[day_idx])
    dry_by = None
    for day in data.days[day_idx + 1:]:
        m = avg(day)
        if m is not None and m < MUD_FROM_PCT:
            dry_by = day.label
            break
    return StretchTrend(now, dry_by)


@dataclass
class Stretch:
    start_km: float
    end_km:   float
    worst:    str          # "mud" | "swamp"
    swamp_share: float = 0.0
    # Тот же участок дороги, пройденный ещё раз (маршрут «туда-обратно»)
    repeats: List["Stretch"] = field(default_factory=list)

    @property
    def length_km(self) -> float:
        return self.end_km - self.start_km

    @property
    def mid_km(self) -> float:
        return (self.start_km + self.end_km) / 2


MAX_GAP_KM = 0.5   # короткий чистый просвет внутри грязи участок не разрывает


def _runs(points: List[Tuple[float, str]], step_km: float) -> List[Stretch]:
    """Участки «грязь/месиво». Разрываются, если между грязными точками
    больше MAX_GAP_KM чистой дороги (асфальт, сухо, нет данных)."""
    runs: List[Stretch] = []
    cur: List[Tuple[float, str]] = []

    def flush():
        if cur:
            start = max(0.0, cur[0][0] - step_km / 2)
            end = cur[-1][0] + step_km / 2
            swamp = sum(1 for _, s in cur if s == "swamp") / len(cur)
            runs.append(Stretch(start, end, "swamp" if swamp >= 0.5 else "mud", swamp))
            cur.clear()

    clean = None   # (первая, последняя) дистанция чистых точек после последней грязной
    for d, s in points:
        if s not in BAD_STATUSES:
            clean = (clean[0], d) if clean else (d, d)
            continue
        if cur and clean and (clean[1] - clean[0]) + step_km > MAX_GAP_KM:
            flush()
        clean = None
        cur.append((d, s))
    flush()
    return runs


def bad_stretches(data: "RouteMapData", min_km: float = 0.5, limit: int = 3) -> List[Stretch]:
    """Самые длинные грязные участки по убыванию длины. Участки, которые
    физически лежат на одной дороге (туда и обратно), объединяются в один."""
    runs = [r for r in _runs(data.points, data.step_km) if r.length_km >= min_km]
    runs.sort(key=lambda r: (-r.length_km, -r.swamp_share))

    cum = _cumulative_km(data.track)

    def coords(st: Stretch, every_km: float = 0.1):
        out, nxt = [], st.start_km
        for (lat, lon), d in zip(data.track, cum):
            if st.start_km <= d <= st.end_km and d >= nxt:
                out.append((lat, lon))
                nxt = d + every_km
        return out

    def same_road(a: Stretch, b: Stretch) -> bool:
        ca, cb = coords(a), coords(b)
        if not ca or not cb:
            return False
        near = sum(1 for p in cb if min(_haversine_km(p, q) for q in ca) <= 0.15)
        return near / len(cb) >= 0.6

    merged: List[Stretch] = []
    for r in runs:
        for m in merged:
            if same_road(m, r):
                m.repeats.append(r)
                break
        else:
            merged.append(r)
    return merged[:limit]


# ─────────────────────────────── Геометрия ───────────────────────────────────

def _cumulative_km(track) -> List[float]:
    cum = [0.0]
    for i in range(1, len(track)):
        cum.append(cum[-1] + _haversine_km(track[i - 1], track[i]))
    return cum


def _haversine_km(a, b) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(h))


def nearest_point_index(track, points) -> Tuple[List[float], List[int]]:
    """Кумулятивная дистанция каждой точки трека и индекс ближайшей
    (по дистанции вдоль трека) контрольной точки."""
    cum = _cumulative_km(track)
    idx = []
    j = 0
    for d in cum:
        while j + 1 < len(points) and abs(points[j + 1][0] - d) <= abs(points[j][0] - d):
            j += 1
        idx.append(j)
    return cum, idx
