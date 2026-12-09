"""Доля глины в верхнем слое почвы (0–5 см) из SoilGrids 2.0 (ISRIC, сетка 250 м).

Один WCS-запрос GeoTIFF на bbox маршрута, затем значения снимаются для каждой
точки. REST-API ISRIC по точкам медленный и с жёстким лимитом, поэтому WCS.
Свой мини-декодер TIFF (deflate, predictor 2, int16) — чтобы не тянуть
numpy/rasterio ради одного растра.

Источник: Poggio et al. (2021), SOIL 7:217–240; https://docs.isric.org/globaldata/soilgrids/
"""

import logging
import struct
import zlib
from typing import List, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

WCS_URL = "https://maps.isric.org/mapserv"
NATIVE_DEG = 0.0025          # шаг сетки, который отдаёт сервис (~250 м)
MAX_PX = 1000                # не просить растр больше 1000×1000
PAD_DEG = 0.01               # запас вокруг bbox маршрута
NODATA = -32768


def _read_tiff_int16(b: bytes) -> Tuple[int, int, List[int], Tuple[float, float, float, float]]:
    """Минимальный декодер одноканального int16 GeoTIFF (тайлы или полосы,
    без сжатия или deflate, predictor 1/2). Возвращает (w, h, пиксели построчно,
    (x0, y0, dx, dy)) — координаты левого верхнего угла и шаг пикселя."""
    bo = "<" if b[:2] == b"II" else ">"
    ifd = struct.unpack(bo + "I", b[4:8])[0]
    n = struct.unpack(bo + "H", b[ifd:ifd + 2])[0]
    fmt = {1: "B", 3: "H", 4: "I", 12: "d", 16: "Q"}
    size = {"B": 1, "H": 2, "I": 4, "d": 8, "Q": 8}
    tags = {}
    for i in range(n):
        e = b[ifd + 2 + 12 * i: ifd + 14 + 12 * i]
        tag, typ, cnt = struct.unpack(bo + "HHI", e[:8])
        f = fmt.get(typ)
        if f is None:
            continue
        nbytes = size[f] * cnt
        raw = e[8:8 + nbytes] if nbytes <= 4 else \
            b[struct.unpack(bo + "I", e[8:12])[0]:][:nbytes]
        tags[tag] = struct.unpack(bo + f * cnt, raw)

    w, h = tags[256][0], tags[257][0]
    if tags.get(258, (16,))[0] != 16 or tags.get(277, (1,))[0] != 1:
        raise ValueError("ожидался одноканальный 16-битный растр")
    compression = tags.get(259, (1,))[0]
    predictor = tags.get(317, (1,))[0]
    signed = tags.get(339, (1,))[0] == 2
    if compression not in (1, 8, 32946):
        raise ValueError(f"сжатие {compression} не поддерживается")

    if 322 in tags:  # тайлы
        tw, th = tags[322][0], tags[323][0]
        offsets, counts = tags[324], tags[325]
    else:            # полосы
        tw, th = w, tags.get(278, (h,))[0]
        offsets, counts = tags[273], tags[279]

    pix = [NODATA] * (w * h)
    tiles_x = (w + tw - 1) // tw
    unpack = struct.Struct(bo + ("h" if signed else "H") * tw)
    for t, (off, cnt) in enumerate(zip(offsets, counts)):
        data = b[off:off + cnt]
        if compression != 1:
            data = zlib.decompress(data)
        ty, tx = divmod(t, tiles_x)
        for r in range(th):
            y = ty * th + r
            if y >= h:
                break
            row = list(unpack.unpack(data[r * tw * 2:(r + 1) * tw * 2]))
            if predictor == 2:
                for c in range(1, tw):
                    row[c] = (row[c] + row[c - 1]) & 0xFFFF
                    if signed and row[c] >= 0x8000:
                        row[c] -= 0x10000
            x0 = tx * tw
            n_cols = min(tw, w - x0)
            pix[y * w + x0: y * w + x0 + n_cols] = row[:n_cols]

    scale = tags.get(33550, (NATIVE_DEG, NATIVE_DEG, 0))
    tie = tags.get(33922, (0, 0, 0, 0, 0, 0))
    return w, h, pix, (tie[3], tie[4], scale[0], scale[1])


def fetch_clay_batch(lat_lon_pairs: list, timeout: int = 60) -> List[Optional[float]]:
    """Доля глины, %, для каждой точки (None — нет данных: город, вода, сбой)."""
    if not lat_lon_pairs:
        return []
    lats = [p[0] for p in lat_lon_pairs]
    lons = [p[1] for p in lat_lon_pairs]
    s, n = min(lats) - PAD_DEG, max(lats) + PAD_DEG
    w_, e = min(lons) - PAD_DEG, max(lons) + PAD_DEG
    nx = min(MAX_PX, max(2, round((e - w_) / NATIVE_DEG)))
    ny = min(MAX_PX, max(2, round((n - s) / NATIVE_DEG)))

    crs = "http://www.opengis.net/def/crs/EPSG/0/4326"
    params = [
        ("map", "/map/clay.map"), ("SERVICE", "WCS"), ("VERSION", "2.0.1"),
        ("REQUEST", "GetCoverage"), ("COVERAGEID", "clay_0-5cm_mean"),
        ("FORMAT", "GEOTIFF_INT16"),
        ("SUBSET", f"X({w_:.5f},{e:.5f})"), ("SUBSET", f"Y({s:.5f},{n:.5f})"),
        ("SUBSETTINGCRS", crs), ("OUTPUTCRS", crs),
        ("SCALESIZE", f"X({nx}),Y({ny})"),
    ]
    resp = requests.get(WCS_URL, params=params, timeout=timeout,
                        headers={"User-Agent": "CheckRouteBot/1.0 (trail moisture analysis)"})
    resp.raise_for_status()
    if not resp.content.startswith((b"II", b"MM")):
        raise ValueError(f"SoilGrids вернул не TIFF: {resp.content[:120]!r}")

    w, h, pix, (x0, y0, dx, dy) = _read_tiff_int16(resp.content)

    def value(col, row):
        if 0 <= col < w and 0 <= row < h:
            v = pix[row * w + col]
            if v not in (NODATA, 0):   # 0 — город/вода/нет почвы
                return v / 10.0        # г/кг → %
        return None

    out: List[Optional[float]] = []
    for lat, lon in lat_lon_pairs:
        col, row = int((lon - x0) / dx), int((y0 - lat) / dy)
        v = value(col, row)
        # Нет почвы прямо под точкой (часто дорога в селе) — среднее соседей в ±2 пикселя
        if v is None:
            near = [value(col + i, row + j) for i in range(-2, 3) for j in range(-2, 3)]
            near = [x for x in near if x is not None]
            v = sum(near) / len(near) if near else None
        out.append(round(v, 1) if v is not None else None)
    return out
