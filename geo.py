"""Track geometry: GPX parsing, distances, checkpoints along the route and their slopes."""

import math

import gpxpy


def haversine_distance(lat1, lon1, lat2, lon2):
    """Distance between two points in km (Haversine formula)"""
    R = 6371  # Earth radius in km
    
    lat1, lon1, lat2, lon2 = map(math.radians, [lat1, lon1, lat2, lon2])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    
    a = math.sin(dlat/2)**2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon/2)**2
    c = 2 * math.asin(math.sqrt(a))
    
    return R * c


def parse_gpx(gpx_file):
    """Parse a GPX file and return a list of points [(lat, lon, elevation), ...]"""
    with open(gpx_file, 'r') as f:
        gpx = gpxpy.parse(f)
    
    points = []
    for track in gpx.tracks:
        for segment in track.segments:
            for point in segment.points:
                points.append((point.latitude, point.longitude, point.elevation or 0))
    
    # No tracks — try routes
    if not points:
        for route in gpx.routes:
            for point in route.points:
                points.append((point.latitude, point.longitude, point.elevation or 0))
    
    # No routes — try waypoints
    if not points:
        for point in gpx.waypoints:
            points.append((point.latitude, point.longitude, point.elevation or 0))
    
    return points


def adaptive_sample_km(total_km: float) -> float:
    """Checkpoint spacing, km: fixed 0.3 for any length (the argument is kept for callers)."""
    return 0.3


def sample_points_by_distance(points, sample_km=5.0):
    """
    Pick points every sample_km kilometres.
    Return a list of (lat, lon, elevation, distance_km).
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
        
        # Travelled another sample_km since the last sampled point
        if cumulative_distance - last_sample_distance >= sample_km:
            sampled.append((lat2, lon2, elev2, cumulative_distance))
            last_sample_distance = cumulative_distance
    
    # Add the last point unless it is too close to the previous one
    last_point = points[-1]
    if cumulative_distance - last_sample_distance > sample_km * 0.3:
        sampled.append((last_point[0], last_point[1], last_point[2], cumulative_distance))
    
    return sampled


def compute_slopes_for_sampled(all_gpx_points: list, sampled_points: list) -> list:
    """
    Compute the slope angle (degrees) for each point in sampled_points
    from the track elevation profile within a ±500 m window along the path
    (least-squares gradient, robust to GPX elevation noise).

    all_gpx_points — [(lat, lon, elev), ...]
    sampled_points — [(lat, lon, elev, dist_km), ...]
    Returns [slope_deg, ...] in the same order.

    Used as an input to apply_surface_modifiers:
    steep slope → fast drainage → lower effective capacity.
    """
    if not all_gpx_points or not sampled_points:
        return [0.0] * len(sampled_points)

    # Build cumulative distances along the full track
    cum_dists = [0.0]
    for i in range(1, len(all_gpx_points)):
        d = haversine_distance(
            all_gpx_points[i-1][0], all_gpx_points[i-1][1],
            all_gpx_points[i][0],   all_gpx_points[i][1],
        )
        cum_dists.append(cum_dists[-1] + d)

    slopes = []
    for _, _, _, s_dist_km in sampled_points:
        # Collect track points within ±0.5 km of the current position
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

        # Least-squares gradient of elevation over distance. Summing |dz| between
        # neighbouring points (as before) accumulated GPX elevation noise, so even flat
        # roads got several degrees of "slope".
        n = len(dists)
        mx = sum(dists) / n
        my = sum(elevs) / n
        sxx = sum((x - mx) ** 2 for x in dists)
        sxy = sum((x - mx) * (y - my) for x, y in zip(dists, elevs))
        slope_ratio = abs(sxy / sxx) / 1000.0 if sxx > 0 else 0.0   # m per m
        slopes.append(round(math.degrees(math.atan(slope_ratio)), 1))

    return slopes
