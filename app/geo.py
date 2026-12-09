"""Geospatial distance and route-risk calculation helpers for Hyderabad relief corridors."""

from __future__ import annotations

import math

from app.models import HazardZone


EARTH_RADIUS_KM = 6371.0


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in kilometers between two lat/lon points."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)

    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    return 2 * EARTH_RADIUS_KM * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _point_to_segment_distance_km(
    px: float,
    py: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
) -> float:
    """Approximate minimum distance in km from point P to segment AB using local planar projection."""
    mean_lat = math.radians((ax + bx + px) / 3.0)
    km_per_deg_lat = 111.32
    km_per_deg_lon = 111.32 * math.cos(mean_lat)

    pax = (ax - px) * km_per_deg_lat
    pay = (ay - py) * km_per_deg_lon
    pbx = (bx - px) * km_per_deg_lat
    pby = (by - py) * km_per_deg_lon

    dx = pbx - pax
    dy = pby - pay
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq == 0.0:
        return math.hypot(pax, pay)

    t = max(0.0, min(1.0, -(pax * dx + pay * dy) / seg_len_sq))
    proj_x = pax + t * dx
    proj_y = pay + t * dy
    return math.hypot(proj_x, proj_y)


def compute_polyline_hazard_exposure(
    geometry: list[list[float]] | list[tuple[float, float]],
    hazards: list[HazardZone],
) -> float:
    """Compute cumulative hazard exposure [0.0, 1.0] along a multi-point route polyline.

    Each hazard zone is counted at most once using its closest segment along the route.
    """
    if not hazards or len(geometry) < 2:
        return 0.0

    exposure = 0.0
    for hz in hazards:
        best_proximity = 0.0
        for idx in range(len(geometry) - 1):
            lat1, lon1 = geometry[idx][0], geometry[idx][1]
            lat2, lon2 = geometry[idx + 1][0], geometry[idx + 1][1]
            dist = _point_to_segment_distance_km(
                hz.lat, hz.lon, lat1, lon1, lat2, lon2
            )
            if dist <= hz.radius_km:
                proximity = 1.0 - 0.5 * (dist / max(hz.radius_km, 0.1))
                if proximity > best_proximity:
                    best_proximity = proximity
        if best_proximity > 0.0:
            exposure += hz.severity * best_proximity
    return min(1.0, round(exposure, 4))


def compute_segment_hazard_exposure(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    hazards: list[HazardZone],
) -> float:
    """Compute cumulative hazard exposure [0.0, 1.0] along a route segment."""
    return compute_polyline_hazard_exposure(
        [(lat1, lon1), (lat2, lon2)], hazards
    )


def compute_vehicle_route_risk(
    *,
    veh_lat: float,
    veh_lon: float,
    wh_lat: float,
    wh_lon: float,
    sh_lat: float,
    sh_lon: float,
    shelter_vulnerability: float,
    terrain_rating: float,
    hazards: list[HazardZone],
    hazard_multiplier: float = 1.0,
    weather_score: float = 0.0,
    delivery_geometry: list[list[float]] | list[tuple[float, float]] | None = None,
) -> float:
    """Compute route risk [0.0, 1.0] for Vehicle -> Warehouse -> Shelter."""
    deadhead_exposure = compute_segment_hazard_exposure(
        veh_lat, veh_lon, wh_lat, wh_lon, hazards
    )
    if delivery_geometry and len(delivery_geometry) >= 2:
        delivery_exposure = compute_polyline_hazard_exposure(
            delivery_geometry, hazards
        )
    else:
        delivery_exposure = compute_segment_hazard_exposure(
            wh_lat, wh_lon, sh_lat, sh_lon, hazards
        )

    raw_hazard = (
        0.25 * deadhead_exposure
        + 0.55 * delivery_exposure
        + 0.25 * shelter_vulnerability
        + 0.12 * max(0.0, min(1.0, weather_score))
    ) * hazard_multiplier

    # Vehicles with high terrain_rating (e.g., amphibious 0.98, all-terrain 0.95)
    # significantly attenuate route hazard compared to standard vans (0.50-0.70).
    vulnerability_factor = 1.50 - (1.02 * terrain_rating)
    risk = raw_hazard * vulnerability_factor
    return round(max(0.01, min(1.0, risk)), 4)
