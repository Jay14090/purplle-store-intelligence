"""
Point-in-polygon helpers for zone detection.

Each camera has a list of zones, each defined as a polygon in image pixel coords.
On every frame, for every tracked person, we ask: which zone is their footpoint in?

Pure stdlib implementation (no shapely dep needed inside Docker).
"""


def point_in_polygon(x, y, polygon):
    """
    Ray-casting algorithm. Returns True if (x, y) is strictly inside the polygon.
    polygon is a list of (x, y) vertices in order.
    """
    n = len(polygon)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = polygon[i]
        xj, yj = polygon[j]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi + 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def find_zone(x, y, zones):
    """
    Given a list of Zone objects (dicts with 'zone_id', 'type', 'polygon'),
    return the zone_id of the first zone whose polygon contains (x, y).
    Returns None if the point is outside all zones.

    Zone order matters: smaller, more-specific zones should be listed first
    in the camera config so they take precedence.
    """
    for z in zones:
        if point_in_polygon(x, y, z["polygon"]):
            return z["zone_id"]
    return None