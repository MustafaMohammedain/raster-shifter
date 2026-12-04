"""Length units and metre <-> degree conversion on an ellipsoid."""

import math

# Exact definitions:
#   international foot = 0.3048 m
#   US survey foot     = 1200/3937 m
UNITS = {
    "m": ("Metres", 1.0),
    "cm": ("Centimetres", 0.01),
    "mm": ("Millimetres", 0.001),
    "ft": ("International feet", 0.3048),
    "ftUS": ("US survey feet", 1200.0 / 3937.0),
}

DEFAULT_UNIT = "m"

# WGS84, used only if the CRS has no readable ellipsoid
WGS84_A = 6378137.0
WGS84_INV_F = 298.257223563


def to_metres(value, unit):
    if unit not in UNITS:
        raise ValueError(f"Unknown unit '{unit}'. Use one of: {', '.join(UNITS)}")
    return float(value) * UNITS[unit][1]


def radii_of_curvature(lat_deg, a=WGS84_A, inv_f=WGS84_INV_F):
    """Return (M, N): meridian and prime-vertical radii of curvature in metres."""
    f = 1.0 / inv_f if inv_f else 0.0
    e2 = f * (2.0 - f)
    s = math.sin(math.radians(lat_deg))
    w = math.sqrt(1.0 - e2 * s * s)
    m = a * (1.0 - e2) / (w ** 3)
    n = a / w
    return m, n


def metres_to_degrees(dx_m, dy_m, lat_deg, a=WGS84_A, inv_f=WGS84_INV_F):
    """Convert an east/north shift in metres to (dlon, dlat) in degrees at lat_deg."""
    m, n = radii_of_curvature(lat_deg, a, inv_f)
    cos_lat = math.cos(math.radians(lat_deg))
    if abs(cos_lat) < 1e-9:
        raise ValueError("Cannot shift east/west at a pole.")
    dlat = math.degrees(dy_m / m)
    dlon = math.degrees(dx_m / (n * cos_lat))
    return dlon, dlat


def east_metres_for_dlon(dlon_deg, lat_deg, a=WGS84_A, inv_f=WGS84_INV_F):
    """Ground east distance (m) that a longitude shift produces at lat_deg."""
    _, n = radii_of_curvature(lat_deg, a, inv_f)
    return math.radians(dlon_deg) * n * math.cos(math.radians(lat_deg))


def north_metres_for_dlat(dlat_deg, lat_deg, a=WGS84_A, inv_f=WGS84_INV_F):
    m, _ = radii_of_curvature(lat_deg, a, inv_f)
    return math.radians(dlat_deg) * m
