"""
Карта маршрута: трек, раскрашенный по состоянию грунта, поверх тайловой подложки.

    from route_map import RouteMapData, render_route_map, bad_stretches

    data = RouteMapData(track=[(lat, lon), ...],
                        points=[(dist_km, status_key), ...],   # по контрольным точкам
                        step_km=0.3)
    png = render_route_map(data)

status_key: "dry" | "wet" | "mud" | "swamp" | "paved" | "nodata".
Тайлы кэшируются на диске (cache/tiles/<style>/z/x/y), так что повторные карты
тех же мест не ходят в сеть.
"""
from __future__ import annotations

import io
import logging
import math
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import cairo
import requests

logger = logging.getLogger(__name__)

Color = Tuple[float, float, float]

# ─────────────────────────────── Настройки ───────────────────────────────────

TILE_STYLES: Dict[str, dict] = {
    "topo": {
        "url": "https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png",
        "subdomains": "abc", "tile_px": 256, "max_zoom": 17,
        "attribution": "© OpenStreetMap contributors, SRTM | © OpenTopoMap (CC-BY-SA)",
    },
    "osm": {
        "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "subdomains": "", "tile_px": 256, "max_zoom": 18,
        "attribution": "© OpenStreetMap contributors",
    },
}
DEFAULT_STYLE = os.getenv("MAP_STYLE", "topo")

TILE_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache", "tiles")
TILE_HEADERS = {"User-Agent": "CheckRouteBot/1.0 (personal trail condition bot)"}

WIDTH = 1080                 # px итоговой картинки
MIN_H, MAX_H = 760, 1350     # высота подгоняется под форму трека в этих пределах
MARGIN = 70                  # отступ трека от краёв, px
LEGEND_H = 64

# Палитра — та же, что в route_card (Tailwind emerald/amber/orange/red)
STATUS_COLORS: Dict[str, Color] = {
    "dry":    (0.204, 0.827, 0.600),
    "wet":    (0.984, 0.749, 0.141),
    "mud":    (0.976, 0.451, 0.086),
    "swamp":  (0.937, 0.267, 0.267),
    "paved":  (0.55, 0.57, 0.60),
    "nodata": (0.80, 0.80, 0.80),
}
STATUS_LABELS = [("dry", "сухо"), ("wet", "влажно"), ("mud", "грязь"),
                 ("swamp", "месиво"), ("paved", "асфальт")]
BAD_STATUSES = {"mud", "swamp"}


# ─────────────────────────────── Данные ──────────────────────────────────────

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


def frost_caption(day: "MapDay") -> str:
    """Строка о мерзлоте на грунтовых участках дня (или пусто)."""
    soil = [i for i, st in enumerate(day.statuses) if st not in ("paved", "nodata")]
    if not soil or not day.phases:
        return ""
    def share(ph):
        n = sum(1 for i in soil if i < len(day.phases) and day.phases[i] == ph)
        return round(100 * n / len(soil))
    lines = []
    if share("frozen"):
        lines.append(f"❄️ Мёрзлый грунт на {share('frozen')}% грунтовки — держит, пока не оттает")
    if share("snow"):
        lines.append(f"🌨 Под снегом {share('snow')}% грунтовки")
    if share("frozen_am"):
        lines.append(f"🌅 Утром мёрзло, днём оттаивает на {share('frozen_am')}% грунтовки — после обеда грязь")
    if share("thaw"):
        lines.append(f"🫠 Оттаивает поверх мерзлоты на {share('thaw')}% грунтовки — грязь, вода не уходит")
    return "\n".join(lines)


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


# ─────────────────────────────── Проекция ────────────────────────────────────

def _world_px(lat: float, lon: float, zoom: int, tile_px: int) -> Tuple[float, float]:
    n = tile_px * (2 ** zoom)
    x = (lon + 180.0) / 360.0 * n
    lat_r = math.radians(max(-85.0, min(85.0, lat)))
    y = (1.0 - math.log(math.tan(lat_r) + 1.0 / math.cos(lat_r)) / math.pi) / 2.0 * n
    return x, y


def _cumulative_km(track) -> List[float]:
    cum = [0.0]
    for i in range(1, len(track)):
        cum.append(cum[-1] + _haversine_km(track[i - 1], track[i]))
    return cum


def _haversine_km(a, b) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(h))


# ─────────────────────────────── Тайлы ───────────────────────────────────────

def _fetch_tile(style: str, z: int, x: int, y: int) -> Optional[bytes]:
    cfg = TILE_STYLES[style]
    n = 2 ** z
    x %= n
    if y < 0 or y >= n:
        return None
    path = os.path.join(TILE_CACHE_DIR, style, str(z), str(x), f"{y}.png")
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        pass
    sub = cfg["subdomains"]
    url = cfg["url"].format(s=sub[(x + y) % len(sub)] if sub else "", z=z, x=x, y=y)
    try:
        resp = requests.get(url, headers=TILE_HEADERS, timeout=15)
        if resp.status_code != 200 or not resp.content.startswith(b"\x89PNG"):
            logger.warning("tile %s HTTP %s", url, resp.status_code)
            return None
    except requests.RequestException as e:
        logger.warning("tile %s: %s", url, e)
        return None
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "wb") as fh:
            fh.write(resp.content)
        os.replace(path + ".tmp", path)
    except OSError:
        pass
    return resp.content


# ─────────────────────────────── Рендер ──────────────────────────────────────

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


def _status_along_track(track, points, step_km) -> Tuple[List[float], List[str]]:
    """Кумулятивная дистанция и статус для каждой точки трека
    (статус ближайшей по дистанции контрольной точки)."""
    cum, idx = nearest_point_index(track, points)
    if not points:
        return cum, ["nodata"] * len(track)
    return cum, [points[j][1] for j in idx]


def _pick_zoom(lats, lons, style, inner_w, inner_h) -> int:
    cfg = TILE_STYLES[style]
    for z in range(cfg["max_zoom"], 2, -1):
        x0, y0 = _world_px(max(lats), min(lons), z, cfg["tile_px"])
        x1, y1 = _world_px(min(lats), max(lons), z, cfg["tile_px"])
        if x1 - x0 <= inner_w and y1 - y0 <= inner_h:
            return z
    return 3


def render_route_map(data: RouteMapData, style: str = DEFAULT_STYLE,
                     stretches: Optional[List[Stretch]] = None,
                     title: Optional[str] = None) -> bytes:
    if style not in TILE_STYLES:
        style = "osm"
    cfg = TILE_STYLES[style]
    tile_px = cfg["tile_px"]
    track = data.track
    lats = [p[0] for p in track]
    lons = [p[1] for p in track]
    if stretches is None:
        stretches = bad_stretches(data)

    # Высота картинки по форме трека (в пределах MIN_H..MAX_H)
    z_probe = 12
    x0, y0 = _world_px(max(lats), min(lons), z_probe, tile_px)
    x1, y1 = _world_px(min(lats), max(lons), z_probe, tile_px)
    aspect = (y1 - y0) / max(1e-6, x1 - x0)
    map_h = int(min(MAX_H, max(MIN_H, (WIDTH - 2 * MARGIN) * aspect + 2 * MARGIN)))
    height = map_h + LEGEND_H

    zoom = _pick_zoom(lats, lons, style, WIDTH - 2 * MARGIN, map_h - 2 * MARGIN)
    # Центр bbox трека → центр картинки
    cx0, cy0 = _world_px(max(lats), min(lons), zoom, tile_px)
    cx1, cy1 = _world_px(min(lats), max(lons), zoom, tile_px)
    origin_x = (cx0 + cx1) / 2 - WIDTH / 2
    origin_y = (cy0 + cy1) / 2 - map_h / 2

    def to_px(lat, lon):
        wx, wy = _world_px(lat, lon, zoom, tile_px)
        return wx - origin_x, wy - origin_y

    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, WIDTH, height)
    ctx = cairo.Context(surface)
    ctx.set_source_rgb(0.93, 0.93, 0.91)
    ctx.paint()

    # Подложка
    tx0, ty0 = int(origin_x // tile_px), int(origin_y // tile_px)
    tx1, ty1 = int((origin_x + WIDTH) // tile_px), int((origin_y + map_h) // tile_px)
    tiles = [(tx, ty) for tx in range(tx0, tx1 + 1) for ty in range(ty0, ty1 + 1)]
    with ThreadPoolExecutor(max_workers=2) as pool:   # политика OSM: ≤2 соединений
        blobs = list(pool.map(lambda t: _fetch_tile(style, zoom, t[0], t[1]), tiles))
    missing = 0
    for (tx, ty), blob in zip(tiles, blobs):
        if blob is None:
            missing += 1
            continue
        try:
            img = cairo.ImageSurface.create_from_png(io.BytesIO(blob))
        except Exception:
            missing += 1
            continue
        ctx.save()
        ctx.translate(tx * tile_px - origin_x, ty * tile_px - origin_y)
        ctx.scale(tile_px / img.get_width(), tile_px / img.get_height())
        ctx.set_source_surface(img, 0, 0)
        ctx.paint()
        ctx.restore()
    if missing:
        logger.warning("route map: %d/%d tiles missing (%s z%d)", missing, len(tiles), style, zoom)

    # Слегка приглушаем подложку, чтобы трек читался
    ctx.set_source_rgba(1, 1, 1, 0.28)
    ctx.rectangle(0, 0, WIDTH, map_h)
    ctx.fill()

    # Трек
    cum, statuses = _status_along_track(track, data.points, data.step_km)
    pts = [to_px(lat, lon) for lat, lon in track]
    ctx.set_line_cap(cairo.LINE_CAP_ROUND)
    ctx.set_line_join(cairo.LINE_JOIN_ROUND)

    # Обводка всего трека
    ctx.set_source_rgba(0.08, 0.08, 0.08, 0.85)
    ctx.set_line_width(11)
    ctx.move_to(*pts[0])
    for p in pts[1:]:
        ctx.line_to(*p)
    ctx.stroke()

    # Цветные участки (соседние точки одного статуса — одним путём)
    i = 0
    while i < len(pts) - 1:
        s = statuses[i]
        j = i
        while j + 1 < len(pts) and statuses[j + 1] == s:
            j += 1
        end = min(j + 1, len(pts) - 1)
        ctx.set_source_rgb(*STATUS_COLORS.get(s, STATUS_COLORS["nodata"]))
        ctx.set_line_width(6.5)
        if s == "nodata":
            ctx.set_dash([8, 6])
        ctx.move_to(*pts[i])
        for p in pts[i + 1:end + 1]:
            ctx.line_to(*p)
        ctx.stroke()
        ctx.set_dash([])
        i = end if end > i else i + 1

    def point_at_km(km):
        k = min(range(len(cum)), key=lambda n: abs(cum[n] - km))
        return pts[k]

    # Метки. Порядок важности: старт/финиш → плохие участки → километры.
    # На маршрутах «туда-обратно» точки совпадают, поэтому раскладываем без
    # наложений: важные метки сдвигаем в сторону с выноской, километры
    # просто пропускаем, если место занято.
    placed: List[Tuple[float, float, float]] = []   # (x, y, r)

    def free(x, y, r):
        return all(math.hypot(x - px, y - py) >= r + pr + 4 for px, py, pr in placed)

    def place(x, y, r, shift=True):
        if free(x, y, r):
            placed.append((x, y, r)); return x, y
        if not shift:
            return None
        for dist in (2.4 * r, 3.6 * r, 4.8 * r):
            for ang in range(0, 360, 30):
                nx = x + dist * math.cos(math.radians(ang - 45))
                ny = y + dist * math.sin(math.radians(ang - 45))
                if MARGIN / 3 < nx < WIDTH - MARGIN / 3 and MARGIN / 3 < ny < map_h - MARGIN / 3 \
                        and free(nx, ny, r):
                    placed.append((nx, ny, r))
                    ctx.set_source_rgba(0.1, 0.1, 0.1, 0.9)
                    ctx.set_line_width(2.5)
                    ctx.move_to(x, y); ctx.line_to(nx, ny); ctx.stroke()
                    return nx, ny
        placed.append((x, y, r)); return x, y

    dark = (0.1, 0.1, 0.1)
    sx, sy = pts[0]
    fx, fy = pts[-1]
    if _haversine_km(track[0], track[-1]) < 1.0:
        x, y = place(sx, sy, 21)
        _badge(ctx, x, y, "S/F", fill=dark, fg=(1, 1, 1), r=21, size=13)
    else:
        x, y = place(sx, sy, 17)
        _badge(ctx, x, y, "S", fill=dark, fg=(1, 1, 1), r=17, size=15)
        x, y = place(fx, fy, 17)
        _badge(ctx, x, y, "F", fill=dark, fg=(1, 1, 1), r=17, size=15)

    stretch_badges = []
    for n, st in enumerate(stretches, 1):   # туда-обратно: одна метка на участок
        stretch_badges.append((place(*point_at_km(st.mid_km), 19), n, st.worst))
    for (x, y), n, worst in stretch_badges:  # после выносок, чтобы линии не легли поверх
        _badge(ctx, x, y, str(n), fill=STATUS_COLORS[worst], fg=(1, 1, 1), r=19, size=20,
               ring=(1, 1, 1))

    total_km = cum[-1]
    step = 5 if total_km <= 40 else 10 if total_km <= 120 else 20
    for km in range(step, int(total_km), step):
        spot = place(*point_at_km(km), 13, shift=False)
        if spot:
            _badge(ctx, spot[0], spot[1], str(km), fill=(1, 1, 1), fg=dark, r=13, size=13)

    if title:
        _title_chip(ctx, title)

    # Атрибуция (обязательна по условиям тайлов)
    _attribution(ctx, cfg["attribution"], map_h)

    # Легенда
    _legend(ctx, map_h, height)

    out = io.BytesIO()
    surface.write_to_png(out)
    return out.getvalue()


# ─────────────────────────────── Мелочи рисования ────────────────────────────

def _font(ctx, size, bold=True):
    ctx.select_font_face("Noto Sans", cairo.FONT_SLANT_NORMAL,
                         cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL)
    ctx.set_font_size(size)


def _badge(ctx, x, y, text, fill, fg, r, size, ring=(0.1, 0.1, 0.1)):
    ctx.arc(x, y, r + 2.5, 0, 2 * math.pi)
    ctx.set_source_rgb(*ring)
    ctx.fill()
    ctx.arc(x, y, r, 0, 2 * math.pi)
    ctx.set_source_rgb(*fill)
    ctx.fill()
    _font(ctx, size)
    ext = ctx.text_extents(text)
    ctx.move_to(x - ext.width / 2 - ext.x_bearing, y - ext.height / 2 - ext.y_bearing)
    ctx.set_source_rgb(*fg)
    ctx.show_text(text)


def _title_chip(ctx, text):
    _font(ctx, 26)
    ext = ctx.text_extents(text)
    pad_x, pad_y, x, y = 16, 12, 18, 18
    w, h = ext.x_advance + 2 * pad_x, 26 + 2 * pad_y
    ctx.set_source_rgba(0.04, 0.04, 0.04, 0.85)
    r = 10
    ctx.new_sub_path()
    ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    ctx.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    ctx.close_path()
    ctx.fill()
    ctx.set_source_rgb(1, 1, 1)
    ctx.move_to(x + pad_x, y + pad_y + 22)
    ctx.show_text(text)


def _attribution(ctx, text, map_h):
    _font(ctx, 13, bold=False)
    ext = ctx.text_extents(text)
    pad = 6
    x = WIDTH - ext.x_advance - 2 * pad
    y = map_h - ext.height - 2 * pad
    ctx.set_source_rgba(1, 1, 1, 0.8)
    ctx.rectangle(x, y, WIDTH - x, map_h - y)
    ctx.fill()
    ctx.set_source_rgb(0.25, 0.25, 0.25)
    ctx.move_to(x + pad, map_h - pad - 2)
    ctx.show_text(text)


def _legend(ctx, map_h, height):
    ctx.set_source_rgb(0.04, 0.04, 0.04)
    ctx.rectangle(0, map_h, WIDTH, height - map_h)
    ctx.fill()
    _font(ctx, 22)
    widths = []
    for _, label in STATUS_LABELS:
        widths.append(34 + ctx.text_extents(label).x_advance)
    gap = 36
    x = (WIDTH - sum(widths) - gap * (len(widths) - 1)) / 2
    cy = map_h + (height - map_h) / 2
    for (key, label), w in zip(STATUS_LABELS, widths):
        ctx.set_source_rgb(*STATUS_COLORS[key])
        ctx.set_line_width(8)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.move_to(x + 2, cy)
        ctx.line_to(x + 22, cy)
        ctx.stroke()
        ctx.set_source_rgb(1, 1, 1)
        ctx.move_to(x + 34, cy + 8)
        ctx.show_text(label)
        x += w + gap


def trend_text(tr: Optional[StretchTrend], last_label: str = "") -> str:
    """«влажность 65%, подсохнет ~вт 15.12» / «…, до вт 15.12 не подсохнет»."""
    if tr is None or tr.moisture_pct is None:
        return ""
    text = f"влажность {tr.moisture_pct}%"
    if tr.dry_by:
        text += f", подсохнет ~{tr.dry_by}"
    elif last_label:
        text += f", до {last_label} не подсохнет"
    return text


def stretches_caption(stretches: List[Stretch],
                      trends: Optional[List[StretchTrend]] = None,
                      last_label: str = "") -> str:
    """Текст под картой: худшие участки по номерам меток."""
    if not stretches:
        return "✅ Сплошных грязных участков длиннее 0.5 км нет"
    names = {"mud": "грязь", "swamp": "месиво"}
    lines = ["⚠️ Худшие участки:"]
    for n, st in enumerate(stretches, 1):
        parts = sorted([st] + st.repeats, key=lambda p: p.start_km)
        spans = ", ".join(f"{p.start_km:.1f}–{p.end_km:.1f}" for p in parts)
        note = " (туда и обратно)" if st.repeats else ""
        lines.append(f"{n}. км {spans} ({st.length_km:.1f} км){note} — {names[st.worst]}")
        extra = trend_text(trends[n - 1] if trends and n - 1 < len(trends) else None, last_label)
        if extra:
            lines.append(f"    {extra}")
    return "\n".join(lines)
