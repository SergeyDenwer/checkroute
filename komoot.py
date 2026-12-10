"""
Import a Komoot tour from a link → GPX file.

Works for public tours and for share links with a share_token
(a private tour shared via link). This is an unofficial endpoint of
the Komoot web app: they have no public API for third-party apps.
"""

import logging
import re
from typing import Optional, Tuple
from urllib.parse import parse_qs, urlparse
from xml.sax.saxutils import escape

import requests

logger = logging.getLogger("checkroute.komoot")

API = "https://www.komoot.com/api/v007/tours/{id}"
_TOUR_RE = re.compile(r"/tour/(\d+)")


class KomootError(Exception):
    """Error carrying a user-facing message."""


def parse_url(url: str) -> Tuple[str, Optional[str]]:
    """(tour id, share_token | None) from a komoot.com/…/tour/123?share_token=… link"""
    u = urlparse(url.strip())
    if not u.netloc.endswith("komoot.com") and not u.netloc.endswith("komoot.de"):
        raise KomootError("Это не ссылка Komoot")
    m = _TOUR_RE.search(u.path)
    if not m:
        raise KomootError("В ссылке нет тура (нужна ссылка вида komoot.com/tour/123…)")
    token = (parse_qs(u.query).get("share_token") or [None])[0]
    return m.group(1), token


def canonical_url(tour_id: str) -> str:
    return f"https://www.komoot.com/tour/{tour_id}"


def fetch_tour(url: str) -> dict:
    """{"id", "name", "url", "points": [(lat, lon, ele), …]}"""
    tour_id, token = parse_url(url)
    params = {"_embedded": "coordinates"}
    if token:
        params["share_token"] = token
    try:
        r = requests.get(API.format(id=tour_id), params=params, timeout=30,
                         headers={"User-Agent": "Mozilla/5.0 (CheckRoute)", "Accept": "application/hal+json"})
    except requests.RequestException as e:
        logger.warning("komoot %s: %s", tour_id, e)
        raise KomootError("Komoot не ответил, попробуй позже")
    if r.status_code in (401, 403):
        raise KomootError("Тур приватный. Сделай его публичным или поделись ссылкой из приложения Komoot")
    if r.status_code == 404:
        raise KomootError("Тур не найден")
    if r.status_code != 200:
        logger.warning("komoot %s: HTTP %s", tour_id, r.status_code)
        raise KomootError(f"Komoot вернул ошибку {r.status_code}")
    d = r.json()
    items = ((d.get("_embedded") or {}).get("coordinates") or {}).get("items") or []
    pts = [(c["lat"], c["lng"], c.get("alt")) for c in items if "lat" in c and "lng" in c]
    if len(pts) < 2:
        raise KomootError("В туре нет трека")
    return {"id": tour_id, "name": d.get("name") or f"Komoot {tour_id}",
            "url": canonical_url(tour_id), "points": pts}


def fetch_speed(url: str) -> Optional[float]:
    """Planned average speed of a tour, km/h (Komoot's distance / duration), or None."""
    try:
        tour_id, token = parse_url(url)
        r = requests.get(API.format(id=tour_id), params={"share_token": token} if token else None,
                         timeout=20, headers={"User-Agent": "Mozilla/5.0 (CheckRoute)",
                                              "Accept": "application/hal+json"})
        if r.status_code != 200:
            return None
        d = r.json()
        dist, dur = d.get("distance"), d.get("duration")
        if not dist or not dur:
            return None
        return round(dist / 1000 / (dur / 3600), 1)
    except Exception as e:
        logger.warning("komoot speed %s: %s", url, e)
        return None


def write_gpx(tour: dict, path: str) -> None:
    rows = []
    for lat, lon, ele in tour["points"]:
        e = f"<ele>{ele:.1f}</ele>" if ele is not None else ""
        rows.append(f'<trkpt lat="{lat:.6f}" lon="{lon:.6f}">{e}</trkpt>')
    with open(path, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<gpx version="1.1" creator="CheckRoute" xmlns="http://www.topografix.com/GPX/1/1">\n'
                f'<trk><name>{escape(tour["name"])}</name><trkseg>\n'
                + "\n".join(rows) + "\n</trkseg></trk>\n</gpx>\n")
