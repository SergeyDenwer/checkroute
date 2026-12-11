"""OpenStreetMap via Overpass: the surface at each checkpoint (from the nearest way,
its surface / tracktype / highway type), the road type, and forest cover."""

import logging
import math
import re
import time
from datetime import datetime

import requests

from net import static_cache_get, static_cache_put

logger = logging.getLogger(__name__)


# Surfaces not worth analysing (there is no mud on them)
PAVED_SURFACES = {"asphalt", "paved", "concrete", "sett"}


# OSM surface values → the keys the model knows (SURFACE_SOIL_MODIFIERS / PAVED_SURFACES).
# Values that are not listed and not known pass through and get loam-like defaults.
SURFACE_ALIASES = {
    "earth": "ground", "soil": "ground", "clay": "ground",
    "pebblestone": "gravel", "rock": "gravel", "rocks": "gravel", "stone": "gravel", "scree": "gravel",
    "woodchips": "compacted",
    "grass_paver": "grass",
    "chipseal": "asphalt",
    "concrete:plates": "concrete", "concrete:lanes": "concrete",
    "paving_stones": "sett", "cobblestone": "sett", "unhewn_cobblestone": "sett", "bricks": "sett",
    "metal": "paved", "wood": "paved",
}


# tracktype (how firm a track is) when there is no surface tag. From the OSM wiki:
# grade1 solid (paved or heavily compacted) … grade5 soft (soil/sand/grass).
TRACKTYPE_SURFACE = {
    "grade1": "fine_gravel",
    "grade2": "compacted",
    "grade3": "mixed",
    "grade4": "ground",
    "grade5": "grass",
}


# highway types without a surface tag that are paved almost everywhere
_PAVED_BY_DEFAULT = {
    "motorway", "trunk", "primary", "secondary", "tertiary",
    "motorway_link", "trunk_link", "primary_link", "secondary_link", "tertiary_link",
    "residential", "living_street", "cycleway", "pedestrian",
}


# minor roads without a surface tag: often unpaved outside towns (Georgia) → firm dirt road
_MINOR_BY_DEFAULT = {"unclassified", "service", "road"}


def normalize_surface(value: str) -> str:
    v = (value or "").strip().lower().split(";")[0]
    return SURFACE_ALIASES.get(v, v)


OVERPASS_URL = "https://overpass-api.de/api/interpreter"


OVERPASS_STATUS_URL = "https://overpass-api.de/api/status"


OVERPASS_FALLBACK_URLS = [
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]


_OVERPASS_HEADERS = {"User-Agent": "CheckRouteBot/1.0 (trail moisture analysis)"}


_OVERPASS_RETRY_CODES = {400, 406, 502, 503, 504}


# OSM highway types that are implicitly paved even without a surface tag


def _overpass_wait_for_slot(timeout: int = 60) -> bool:
    """
    Check Overpass API status and wait for a free slot.
    Returns True if a slot is available or the status page is unreachable (optimistic).
    Returns False only if the server explicitly asks to wait and the timeout has expired.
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
                        "Overpass status page unavailable (%d attempts, HTTP %s), continuing",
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
                    logger.info("Overpass: slot in %.0fs, waiting...", wait)
                    time.sleep(min(wait, deadline - time.time()))
                    continue
                except ValueError:
                    pass
            # Unknown response format — continue optimistically
            logger.warning("Overpass status not recognised, continuing: %.150s", text[:150])
            return True
        except Exception as e:
            consecutive_failures += 1
            logger.warning("Overpass status check failed (%d): %s", consecutive_failures, e)
            if consecutive_failures >= 3:
                logger.warning("Overpass status unavailable, proceeding with the request")
                return True
            time.sleep(3)
    return False


def _overpass_post(query: str, timeout: int) -> requests.Response:
    """POST request to Overpass; on server errors tries the fallback servers."""
    urls = [OVERPASS_URL] + OVERPASS_FALLBACK_URLS
    last_resp = None
    last_exc = None
    for url in urls:
        try:
            resp = requests.post(url, data={"data": query}, timeout=timeout,
                                 headers=_OVERPASS_HEADERS)
            if resp.status_code == 200:
                # Some mirrors, when broken, return 200 with an HTML error page
                # instead of JSON — treat it as a server failure and move to the next one.
                try:
                    resp.parsed = resp.json()     # parsed once; callers read .parsed
                    return resp
                except ValueError:
                    m = re.search(r"Error</strong>:\s*([^<]+)", resp.text)
                    reason = m.group(1).strip() if m else resp.text[:150]
                    last_exc = ValueError(f"Overpass {url} returned non-JSON: {reason}")
                    logger.warning("Overpass %s returned 200 but not JSON (%s), trying the next one",
                                   url, reason)
                    continue
            if resp.status_code not in _OVERPASS_RETRY_CODES:
                return resp
            last_resp = resp
            logger.warning("Overpass %s returned HTTP %s, trying the next one", url, resp.status_code)
        except Exception as e:
            last_exc = e
            logger.warning("Overpass %s unavailable: %s, trying the next one", url, e)
    if last_resp is not None:
        return last_resp
    raise last_exc


def _dist_to_polyline_m(lat: float, lon: float, geom: list) -> float:
    """Distance from a point to a polyline (way geometry), metres. Local equirectangular
    projection — exact enough within the 30 m search radius."""
    k = math.cos(math.radians(lat)) * 111_320.0
    px, py = 0.0, 0.0
    pts = [((n["lon"] - lon) * k, (n["lat"] - lat) * 111_320.0) for n in geom]
    if len(pts) == 1:
        return math.hypot(*pts[0])
    best = float("inf")
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        dx, dy = x2 - x1, y2 - y1
        L2 = dx * dx + dy * dy
        t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / L2))
        best = min(best, math.hypot(x1 + t * dx - px, y1 + t * dy - py))
    return best


# Ways this much farther than the nearest one still count as "the same road"
# (overlapping or doubled ways, GPS offset of the track).
SAME_ROAD_M = 6.0


def way_surface(tags: dict):
    """Surface of a way from its tags: surface → tracktype → highway type.
    Returns (surface, source) or (None, None) when the tags say nothing."""
    if tags.get("surface"):
        return normalize_surface(tags["surface"]), "surface"
    if tags.get("tracktype") in TRACKTYPE_SURFACE:
        return TRACKTYPE_SURFACE[tags["tracktype"]], "tracktype"
    hw = tags.get("highway")
    if hw in _PAVED_BY_DEFAULT:
        return "asphalt", "highway"
    if hw in _MINOR_BY_DEFAULT:
        return "compacted", "highway"
    return None, None


def _find_surface_for_point(lat: float, lon: float, ways: list, radius_m: float) -> str:
    """Surface at a track point from preloaded OSM ways with geometry.

    The nearest way (by distance to its line, not to its nodes) is the road we are on.
    Ways within SAME_ROAD_M of it are treated as the same road, and the most specific
    tag among them wins (surface > tracktype > highway type). A farther road never
    overrides the nearest one — a tagged highway next to an untagged track is not the track.
    Nothing nearby, or no informative tags → "ground"."""
    nearby = []
    for el in ways:
        geom = el.get("geometry") or []
        if not geom:
            continue
        d = _dist_to_polyline_m(lat, lon, geom)
        if d <= radius_m:
            nearby.append((d, el))
    if not nearby:
        return "ground"

    nearby.sort(key=lambda x: x[0])
    same = [el for d, el in nearby if d <= nearby[0][0] + SAME_ROAD_M]
    rank = {"surface": 0, "tracktype": 1, "highway": 2}
    best = None
    for el in same:
        surf, src = way_surface(el.get("tags", {}))
        if surf and (best is None or rank[src] < rank[best[1]]):
            best = (surf, src)
    if best is None:
        logger.debug("_find_surface (%.5f, %.5f) highway=%s → ground", lat, lon,
                     [el.get("tags", {}).get("highway") for el in same])
        return "ground"
    return best[0]


def _nearest_highway(lat: float, lon: float, ways: list, radius_m: float):
    """OSM highway type of the nearest way within radius_m (None when nothing is near)."""
    best = None
    for el in ways:
        geom = el.get("geometry") or []
        if not geom:
            continue
        d = _dist_to_polyline_m(lat, lon, geom)
        if d <= radius_m and (best is None or d < best[0]):
            best = (d, el.get("tags", {}).get("highway"))
    return best[1] if best else None


def _point_in_polygon(lat: float, lon: float, nodes: list) -> bool:
    """
    Ray-casting point-in-polygon test.
    nodes — list of {'lat': ..., 'lon': ...} from an OSM way geometry.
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
    ONE Overpass query for all points: surfaces (highway around:30) +
    forest canopy (natural=wood / landuse=forest within the route bbox).

    Returns (surfaces: List[str], forest_flags: List[bool], highways: List[str | None]) in the
    same order; highways — the OSM highway type of the nearest road (a proxy for traffic).

    Merging two queries into one halves the load on Overpass —
    critical for /batch, where 6 routes × 2 queries = 12 calls → rate limit.
    With the merged query: 6 calls → within the limit.
    """
    if not lat_lon_pairs:
        return [], [], []

    lats = [lat for lat, lon in lat_lon_pairs]
    lons = [lon for lat, lon in lat_lon_pairs]
    bbox = f"{min(lats)-0.01},{min(lons)-0.01},{max(lats)+0.01},{max(lons)+0.01}"

    # Highway section: around:30 for each point
    highway_clauses = "".join(
        f"way(around:30,{lat},{lon})[highway];"
        for lat, lon in lat_lon_pairs
    )

    # Merged query:
    # .hways — highway ways for surface detection
    # .forest_rels — forest relations (large forests mapped as relations)
    # .fways — forest ways (direct + member ways of the relations)
    # The final union returns both sets in one response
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
        return ["error"] * len(lat_lon_pairs), [False] * len(lat_lon_pairs), [None] * len(lat_lon_pairs)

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
                return ["error"] * len(lat_lon_pairs), [False] * len(lat_lon_pairs), [None] * len(lat_lon_pairs)
            continue
        if resp.status_code in (502, 503, 504):
            delay = min(5 * (attempt + 1), 60)
            logger.warning("fetch_surface_and_forest_batch HTTP %s, retry in %ds", resp.status_code, delay)
            time.sleep(delay)
            continue
        if resp.status_code != 200:
            logger.warning("fetch_surface_and_forest_batch HTTP %s → error/False", resp.status_code)
            return ["error"] * len(lat_lon_pairs), [False] * len(lat_lon_pairs), [None] * len(lat_lon_pairs)

        elements = resp.parsed.get("elements", [])
        break

    if elements is None:
        return ["error"] * len(lat_lon_pairs), [False] * len(lat_lon_pairs), [None] * len(lat_lon_pairs)

    # Split by presence of the highway tag
    highway_elements = [el for el in elements if "highway" in el.get("tags", {})]
    forest_elements  = [el for el in elements if "highway" not in el.get("tags", {})]

    # Surfaces: reuse the existing _find_surface_for_point logic
    surfaces = [
        _find_surface_for_point(lat, lon, highway_elements, radius_m=30)
        for lat, lon in lat_lon_pairs
    ]

    highways = [_nearest_highway(lat, lon, highway_elements, radius_m=30) for lat, lon in lat_lon_pairs]

    # Forest canopy: polygons from forest_elements (at least 3 nodes)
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

    return surfaces, forest_flags, highways


# ─────────────────────────── Static data cache ────────────────────────────────
# Surface, forest and terrain along a route barely change, while Overpass and
# Open-Elevation are regularly down. Successful responses are stored on disk keyed by a hash of the points.
# The kind names carry a version: bump it when the way the cached values are derived changes.
OSM_CACHE_KIND = "osm3"     # v2: distance to the way line, nearest road wins, tracktype; v3: highway type


def fetch_surface_and_forest_batch(lat_lon_pairs: list):
    """Surfaces, forest canopy and nearest highway type, with a disk cache
    (see _fetch_surface_and_forest_batch_net)."""
    cached = static_cache_get(OSM_CACHE_KIND, lat_lon_pairs)
    if cached is not None:
        logger.info("fetch_surface_and_forest_batch: cache hit (%d points)", len(lat_lon_pairs))
        return cached["surfaces"], cached["forest"], cached.get("highways") or [None] * len(lat_lon_pairs)

    surfaces, forest, highways = _fetch_surface_and_forest_batch_net(lat_lon_pairs)
    if surfaces and all(s == "error" for s in surfaces):
        # Overpass unavailable — stale data is better than none
        stale = static_cache_get(OSM_CACHE_KIND, lat_lon_pairs, allow_stale=True)
        if stale is not None:
            logger.warning("fetch_surface_and_forest_batch: Overpass unavailable, using stale cache")
            return stale["surfaces"], stale["forest"], stale.get("highways") or [None] * len(lat_lon_pairs)
    elif surfaces:
        static_cache_put(OSM_CACHE_KIND, lat_lon_pairs, {"surfaces": surfaces, "forest": forest, "highways": highways})
    return surfaces, forest, highways
