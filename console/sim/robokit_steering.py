"""Controller-side trajectory synthesis on calibrated straight workshop roads."""
import math


def angle(a, b):
    return math.atan2(b[1] - a[1], b[0] - a[0])


def bend(a, b, c):
    """Round an ordinary internal corner. Stop, reverse and service marks never call this."""
    first, second = angle(a, b), angle(b, c)
    delta = math.remainder(second - first, math.tau)
    if not 0.01 < abs(delta) <= math.pi / 2 + 1e-4:
        return None
    # Nominal 1.30 m leaves a margin over 1.270. Reserve both ends of
    # each straight so adjacent independently rounded turns cannot overlap.
    radius = 1.30
    d = radius * math.tan(abs(delta) / 2)
    if min(math.dist(a, b), math.dist(b, c)) < 2 * max(1.30, d) + 0.5:
        return None
    side = math.copysign(1, delta)
    entry = (b[0] - d * math.cos(first), b[1] - d * math.sin(first))
    center = (entry[0] - side * radius * math.sin(first), entry[1] + side * radius * math.cos(first))
    n = max(4, math.ceil(abs(delta) / 0.04))
    arc = [entry]
    for i in range(1, n + 1):
        yaw = first + delta * i / n
        arc.append((center[0] + side * radius * math.sin(yaw), center[1] - side * radius * math.cos(yaw)))
    return arc


def route(controller, segment, vmax):
    """Only blend through ordinary interior points of one accepted TCP list."""
    u = controller
    a, b = segment['source_id'], segment['id']
    target = u.points[b]
    if (
        len(u.queue) < 2
        or segment['task_id'] not in u.through
        or b in u.align_points
        and u.point_roles.get(b) != 'turn'
        or (a, b) in u.reverse
        or segment.get('operation')
        or u.point_roles.get(b) not in ('road', 'stop', 'junction', 'gate', 'turn')
        or u.incident
        and not u.incident.fired
        and u.incident.kind.endswith('-failure')
        or getattr(u, 'fail_after_stop', None) == segment['task_id']
    ):
        return [target], 0.0
    following = u.queue[1]
    c = following['id']
    if (b, c) in u.reverse or c not in u.points or following.get('operation'):
        return [target], 0.0
    p, q = u.points[a], u.points[c]
    if abs(math.remainder(angle(p, target) - angle(target, q), math.tau)) <= 0.01:
        # Even a short straight between two vertices must be able to stop.
        return [target], min(vmax, following.get('max_speed', vmax), math.sqrt(1.5 * math.dist(target, q)))
    smooth = bend(p, target, q)
    if smooth:
        return smooth, min(vmax, 0.68, following.get('max_speed', vmax))
    return [target], 0.0
