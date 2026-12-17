"""Read-only physical reference layer for the exact running simulation map."""

from http.client import HTTPException
import math


def number(value):
    return type(value) in (float, int) and math.isfinite(value)


def rectangles(entries):
    result = []
    if not isinstance(entries, (list, tuple)) or len(entries) > 4096:
        return []
    for row in entries:
        if (
            not isinstance(row, (list, tuple))
            or len(row) != 4
            or not all(number(value) for value in row)
            or row[2] <= 0
            or row[3] <= 0
        ):
            return []
        result.append(dict(zip(('x', 'y', 'width', 'height'), row)))
    return result


def reference_layer(fleet, store, map_id, document, runtime):
    try:
        if getattr(fleet, 'lightweight', False):
            if fleet.size or fleet.demo or fleet.map_id != map_id:
                return []
            actual = fleet.map()
            if actual.get('map_id') != map_id or actual.get('session') != fleet.session:
                return []
        else:
            version = runtime.get('map_version')
            if not version or not runtime.get('fresh') or not runtime.get('connected'):
                return []
            with store.lock:
                saved = store.state()
            if (saved.get('gazebo_map_version'), saved.get('gazebo_map_id')) != (version, map_id):
                return []
            actual = fleet.map()
            if (
                not actual.get('connection')
                or actual.get('connection') != runtime.get('connection')
                or actual.get('map_version') != version
                or actual.get('map_name') != document['header']['mapName']
                or actual.get('fixture_map') is not None
            ):
                return []
        # A reused name or version from a different scene is insufficient.
        points = {p['instanceName']: p['pos'] for p in document['advancedPointList']}
        stations = actual['stations']
        if not points or set(stations) != set(points):
            return []
        for name, point in points.items():
            for axis in ('x', 'y'):
                coordinate = stations[name]['pos'][axis]
                if not number(coordinate) or coordinate != point[axis]:
                    return []
        return rectangles(actual.get('obstacles'))
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, HTTPException, RecursionError):
        # An unavailable simulator must not prevent opening the saved SMAP.
        return []
