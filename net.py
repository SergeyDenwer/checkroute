"""HTTP with retries and the on-disk JSON caches shared by the data sources
(Open-Meteo, OpenTopoData, Overpass, SoilGrids)."""

import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta

import requests

logger = logging.getLogger(__name__)


class WeatherLimitError(Exception):
    """Open-Meteo hourly/daily limit exhausted — retrying requests is pointless."""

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
    """429 from Open-Meteo with an hourly/daily limit → WeatherLimitError (the per-minute one is retried)."""
    try:
        reason = resp.json().get("reason", "")
    except ValueError:
        return
    if "Hourly" in reason or "Daily" in reason:
        logger.warning("Open-Meteo: %s", reason)
        raise WeatherLimitError(reason)


class HTTPStatusError(Exception):
    """A response code that a retry won't fix (4xx other than 429)."""


def http_get_retry(url, params=None, timeout=60, max_retries=10, base_delay=2):
    """
    GET request with exponential backoff.
    Retries on 429 / 5xx / timeout / network errors; a 4xx other than 429 is the request's
    own fault and raises HTTPStatusError at once.
    max_retries=10: the sleeps add up to ~8 minutes over a chain of failures.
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
                logger.warning("GET %s HTTP %s, retry %d/%d in %ds",
                               url.split("?")[0], resp.status_code,
                               attempt + 1, max_retries, delay)
                time.sleep(delay)
                continue
            if 400 <= resp.status_code < 500:
                raise HTTPStatusError(f"HTTP {resp.status_code}: {resp.text[:200]}")
            raise Exception(f"HTTP {resp.status_code}: {resp.text[:200]}")
        except (WeatherLimitError, HTTPStatusError):
            raise
        except requests.exceptions.Timeout:
            delay = min(base_delay * (2 ** attempt), 120)
            logger.warning("GET %s timeout, retry %d/%d in %ds",
                           url.split("?")[0], attempt + 1, max_retries, delay)
            time.sleep(delay)
        except Exception as e:
            if attempt < max_retries - 1:
                delay = min(base_delay * (2 ** attempt), 120)
                logger.warning("GET %s: %s, retry %d/%d in %ds",
                               url.split("?")[0], e, attempt + 1, max_retries, delay)
                time.sleep(delay)
            else:
                raise
    raise Exception(f"GET {url.split('?')[0]} did not respond after {max_retries} attempts")


def read_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_json(path: str, value) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # thread id too: concurrent requests in one process may write the same cell
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(value, f)
        os.replace(tmp, path)
    except OSError as e:
        logger.warning("cache write failed: %s", e)


STATIC_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache")


STATIC_CACHE_TTL_DAYS = int(os.getenv("STATIC_CACHE_TTL_DAYS", "30"))


def _static_cache_path(kind: str, lat_lon_pairs: list) -> str:
    raw = ";".join(f"{lat:.5f},{lon:.5f}" for lat, lon in lat_lon_pairs)
    digest = hashlib.sha1(raw.encode()).hexdigest()[:16]
    return os.path.join(STATIC_CACHE_DIR, f"{kind}_{digest}.json")


def static_cache_get(kind: str, lat_lon_pairs: list, allow_stale: bool = False):
    path = _static_cache_path(kind, lat_lon_pairs)
    try:
        age_days = (time.time() - os.path.getmtime(path)) / 86400
        if age_days > STATIC_CACHE_TTL_DAYS and not allow_stale:
            return None
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def static_cache_put(kind: str, lat_lon_pairs: list, value) -> None:
    write_json(_static_cache_path(kind, lat_lon_pairs), value)   # unique tmp name per thread
