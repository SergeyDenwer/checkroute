"""
Route computation result: data structures, verdict from the mud share,
muddy sections and their drying trend. Used by pipeline and analysis_store.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

BAD_STATUSES = {"mud", "swamp"}


# ─────────────────────────────── Verdict ─────────────────────────────────────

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
    rain_now:        bool  = False  # raining right now — hide the gauge/state
    map_data:        Optional[object] = None  # RouteMapData: track and per-day state


def compute_condition_index(
    dry_pct: float,
    wet_pct: float,
    mud_pct: float,
    swamp_pct: float,
) -> int:
    """
    Share of mud and slop in the unpaved distance, 0–100 %.
    Checkpoints are evenly spaced; asphalt is excluded from the denominator:
    10 km of mud over 100 km unpaved — 10 %, 3 km of mud over 3 km — 100 %.
    "Damp" is not counted: it gets you dirty but is still rideable.
    """
    return min(100, max(0, round(mud_pct + swamp_pct)))


# Verdict thresholds by mud share, %. Adjustable via env without a restart:
# MUD_CAN_RIDE, MUD_PROBABLY_CAN, MUD_PROBABLY_CANNOT
def verdict_from_ci(ci: int) -> tuple:
    """
    Verdict from the mud share. Returns (emoji_text, level), level 1 (no-go) … 4 (go).
    The thresholds are initial values, to be tuned on real rides.
    """
    can      = int(os.getenv("MUD_CAN_RIDE",        "10"))
    prob_can = int(os.getenv("MUD_PROBABLY_CAN",    "25"))
    prob_no  = int(os.getenv("MUD_PROBABLY_CANNOT", "45"))
    if ci <= can:       return "✅ МОЖНО",          4
    if ci <= prob_can:  return "🟢 СКОРЕЕ МОЖНО",   3
    if ci <= prob_no:   return "🟠 СКОРЕЕ НЕЛЬЗЯ",  2
    return                     "🔴 НЕЛЬЗЯ",          1


# ─────────────────────────────── Per-day track ────────────────────────────────

@dataclass
class RouteMapData:
    track:   List[Tuple[float, float]]          # all GPX points (lat, lon)
    points:  List[Tuple[float, str]]            # (dist_km, status_key) of checkpoints
    step_km: float = 0.3                        # checkpoint spacing
    days:    List["MapDay"] = field(default_factory=list)  # today + forecast
    info:    List[dict] = field(default_factory=list)      # per point: surface, forest, moisture
    second_opinion: Optional[dict] = None                  # cross-check against Open-Meteo (for today)
    rain_now: bool = False                                 # rain at the time of analysis
    snow_now: bool = False                                 # snow (without rain) at the time of analysis

    def for_day(self, day: "MapDay") -> "RouteMapData":
        """Same track and points, but with statuses for the selected day."""
        return RouteMapData(self.track, [(d, st) for (d, _), st in zip(self.points, day.statuses)],
                            self.step_km)


@dataclass
class MapDay:
    """Track state for a single day — for switching the map between days."""
    date:     str                 # ISO, "2026-12-12"
    label:    str                 # "сегодня", "завтра", "сб 12.12"
    level:    int                 # verdict 0 (rain) … 4 (go)
    statuses: List[str]           # status of each checkpoint (in order)
    rain_mm:  float = 0.0         # mean daily precipitation along the route
    moisture: List[Optional[int]] = field(default_factory=list)  # moisture index, % (None — asphalt/no data)
    phases:   List[Optional[str]] = field(default_factory=list)  # frost: None | "frozen" | "thaw"
    # per point "wetter than X% of days over 45 days" — a common scale for comparing models
    our_rel:  List[Optional[int]] = field(default_factory=list)  # our model
    om_rel:   List[Optional[int]] = field(default_factory=list)  # Open-Meteo (~10 km grid)


# ─────────────────────────────── Muddy sections ─────────────────────────────

# Lower bound of "mud" in % of layer capacity (see STATUS_THRESHOLDS in the model)
MUD_FROM_PCT = 45


@dataclass
class StretchTrend:
    moisture_pct: Optional[int]   # mean moisture of the section on the selected day
    dry_by: Optional[str]         # first following day when the section becomes drier than "mud"


def stretch_trend(data: "RouteMapData", day_idx: int, st: Stretch) -> StretchTrend:
    """Mean moisture of the section's points (all out-and-back passes) on the selected day
    and the first following day when it drops below the "mud" bound."""
    spans = [(p.start_km, p.end_km) for p in [st] + st.repeats]
    members = [i for i, (d, _) in enumerate(data.points)
               if any(a <= d <= b for a, b in spans)]

    def avg(day):
        # Frozen points are "dry" only while the frost lasts — that is not drying out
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
    # The same stretch of road ridden again (an out-and-back route)
    repeats: List["Stretch"] = field(default_factory=list)

    @property
    def length_km(self) -> float:
        return self.end_km - self.start_km

    @property
    def mid_km(self) -> float:
        return (self.start_km + self.end_km) / 2


MAX_GAP_KM = 0.5   # a short clean gap inside mud does not split the section


def _runs(points: List[Tuple[float, str]], step_km: float) -> List[Stretch]:
    """"Mud/slop" sections. Split when there is more than MAX_GAP_KM of clean road
    (asphalt, dry, no data) between muddy points."""
    runs: List[Stretch] = []
    cur: List[Tuple[float, str]] = []

    def flush():
        if cur:
            start = max(0.0, cur[0][0] - step_km / 2)
            end = cur[-1][0] + step_km / 2
            swamp = sum(1 for _, s in cur if s == "swamp") / len(cur)
            runs.append(Stretch(start, end, "swamp" if swamp >= 0.5 else "mud", swamp))
            cur.clear()

    clean = None   # (first, last) distance of clean points after the last muddy one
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
    """Longest muddy sections, sorted by length descending. Sections that
    physically lie on the same road (out and back) are merged into one."""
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


# ─────────────────────────────── Geometry ───────────────────────────────────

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
    """Cumulative distance of each track point and the index of the nearest
    checkpoint (by distance along the track)."""
    cum = _cumulative_km(track)
    idx = []
    j = 0
    for d in cum:
        while j + 1 < len(points) and abs(points[j + 1][0] - d) <= abs(points[j][0] - d):
            j += 1
        idx.append(j)
    return cum, idx
