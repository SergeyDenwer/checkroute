"""Terrain from SRTM 30 m via OpenTopoData: aspect, slope and topographic position
(hollow / ridge) around each checkpoint."""

import logging
import math
import threading
import time

from net import http_get_retry, static_cache_get, static_cache_put

logger = logging.getLogger(__name__)


# Open-Meteo Elevation API (Copernicus DEM GLO-90, no key, up to 100 points per request).
# api.open-elevation.com was used before, but it regularly returned 429 and hung.
# Elevations: OpenTopoData public API, SRTM 30 m. Its limits are per request (100 locations,
# 1 request/s, 1000/day), not per location. The Open-Meteo elevation API counted every
# location against the same quota as the weather (a route took ~2000 of 5000/hour).
ELEVATION_URL = "https://api.opentopodata.org/v1/srtm30m"


ELEVATION_CHUNK = 100


ELEVATION_MIN_INTERVAL_S = 1.1


_elevation_last_call = 0.0


_elevation_lock = threading.Lock()


def _fetch_elevations(locations: list) -> list:
    """Elevations (m, None where unknown) for [(lat, lon), ...], in order."""
    global _elevation_last_call
    out = []
    for i in range(0, len(locations), ELEVATION_CHUNK):
        chunk = locations[i:i + ELEVATION_CHUNK]
        # the 1 request/s limit is per service, not per analysis: hold the lock across
        # the wait and the call
        with _elevation_lock:
            wait = _elevation_last_call + ELEVATION_MIN_INTERVAL_S - time.time()
            if wait > 0:
                time.sleep(wait)
            resp = http_get_retry(ELEVATION_URL, params={
                "locations": "|".join(f"{la:.6f},{lo:.6f}" for la, lo in chunk),
            }, timeout=30, max_retries=5)
            _elevation_last_call = time.time()
        res = resp.json().get("results") or []
        if len(res) != len(chunk):
            raise Exception(f"elevation: expected {len(chunk)} results, got {len(res)}")
        out.extend(r.get("elevation") for r in res)
    return out


# Topographic position: point elevation minus the mean of a ring around it.
# Negative — a hollow / valley floor that collects water from the slopes; positive — a ridge.
TPI_RING_M = 250.0


def _fetch_terrain_batch_net(lat_lon_pairs: list) -> list:
    """
    Terrain around each point from the 30 m SRTM DEM (see _fetch_elevations):
    7 elevations per point — the centre, +100 m north and east
    (gradient → aspect and terrain slope) and a ring of 4 points at TPI_RING_M (N/E/S/W).

      dz/dy = (elev_N − elev_C) / 100, dz/dx = (elev_E − elev_C) / 100   [m/m]
      aspect        = atan2(−dz/dx, −dz/dy) mod 360   [°, downslope direction]; None if flat
      terrain_slope = degrees(atan(|∇z|))             [°]
      tpi           = elev_C − mean(ring)             [m]

    The longitude offsets are divided by cos(lat), so all offsets are physically the same.
    Returns [{"aspect", "slope", "tpi"} | None, ...]; on an API error — all None
    (neutral factors, does not break the simulation).
    """
    if not lat_lon_pairs:
        return []

    D100 = 100.0 / 111_320.0
    DR = TPI_RING_M / 111_320.0
    locations = []
    for lat, lon in lat_lon_pairs:
        kx = 1.0 / max(0.01, math.cos(math.radians(lat)))
        locations += [
            (lat, lon),
            (lat + D100, lon), (lat, lon + D100 * kx),
            (lat + DR, lon), (lat - DR, lon), (lat, lon + DR * kx), (lat, lon - DR * kx),
        ]
    per = 7

    try:
        elev = _fetch_elevations(locations)
    except Exception as e:
        logger.warning("fetch_terrain_batch: all attempts failed: %s", e)
        return [None] * len(lat_lon_pairs)

    if len(elev) != len(locations):
        logger.warning("fetch_terrain_batch: expected %d results, got %d", len(locations), len(elev))
        return [None] * len(lat_lon_pairs)

    results = []
    for i in range(len(lat_lon_pairs)):
        ec, en, ee, *ring = elev[i * per:(i + 1) * per]
        if ec is None or en is None or ee is None:
            results.append(None)
            continue
        dz_dy = (en - ec) / 100.0
        dz_dx = (ee - ec) / 100.0
        grad = math.hypot(dz_dx, dz_dy)
        ring = [e for e in ring if e is not None]
        results.append({
            "aspect": round(math.degrees(math.atan2(-dz_dx, -dz_dy)) % 360, 1) if grad >= 1e-4 else None,
            "slope":  round(math.degrees(math.atan(grad)), 1),
            "tpi":    round(ec - sum(ring) / len(ring), 1) if len(ring) >= 3 else None,
        })

    n_valid = sum(1 for r in results if r is not None)
    logger.info("fetch_terrain_batch: %d/%d valid", n_valid, len(lat_lon_pairs))
    return results


TERRAIN_CACHE_KIND = "terrain"


def fetch_terrain_batch(lat_lon_pairs: list) -> list:
    """Terrain aspect, slope and TPI with a permanent disk cache (see _fetch_terrain_batch_net)."""
    cached = static_cache_get(TERRAIN_CACHE_KIND, lat_lon_pairs, allow_stale=True)  # terrain does not change
    if cached is not None:
        logger.info("fetch_terrain_batch: cache hit (%d points)", len(lat_lon_pairs))
        return cached
    try:
        results = _fetch_terrain_batch_net(lat_lon_pairs)
    except Exception as e:  # e.g. a non-JSON response from the service
        logger.warning("fetch_terrain_batch: %s", e)
        return [None] * len(lat_lon_pairs)
    if any(r is not None for r in results):
        static_cache_put(TERRAIN_CACHE_KIND, lat_lon_pairs, results)
    return results
