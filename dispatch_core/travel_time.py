"""Pure motion-time estimates for authorized legs of a forklift job, in SI units."""
import math


def straight(length, speed, a=0.55, d=0.75, entry=0.0, exit=0.0):
    """Duration of a trapezoidal (or triangular) speed profile between two known speeds."""
    if length <= 1e-9:
        return 0.0
    entry = min(speed, entry)
    exit = min(speed, exit)
    peak = min(speed, math.sqrt((2 * a * d * length + d * entry**2 + a * exit**2) / (a + d)))
    rise = max(0.0, peak - entry) / a
    fall = max(0.0, peak - exit) / d
    coast = max(0.0, length - 0.5 * (rise * (entry + peak) + fall * (exit + peak)))
    return rise + fall + coast / peak


def duration(edges, pose, profile, *, entry=0.0):
    """Run a separate estimator, with no access to a controller's simulation state."""
    transit = stopped = rolling = 0.0
    yaw = pose
    length = 0.0
    initial = max(0.0, entry)
    prev = None
    acc, dec = profile['acceleration'], profile['braking']
    radius = profile['radius']
    for bearing, meters, vmax, reverse, smooth in edges:
        delta = abs(math.remainder(bearing - yaw, math.tau)) if yaw is not None else 0.0
        if prev and (delta > 0.01 or vmax != prev[2] or reverse != prev[3]):
            d = radius * math.tan(delta / 2) if delta <= math.pi / 2 + 1e-5 else math.inf
            if (
                delta > 0.01
                and prev[-1]
                and not reverse
                and not prev[3]
                and min(prev[1], meters) >= 2 * max(radius, d) + 0.5
                and min(prev[2], vmax) >= profile['bend']
            ):
                terminal = profile['bend']
                rolling += radius * delta / terminal
                length -= d
                meters -= d
            else:
                terminal = 0.0
                stopped += delta / profile['pivot']
            transit += straight(length, prev[2], acc, dec, initial, terminal)
            length, initial = 0.0, terminal
        elif not prev:
            if delta > 0.041:
                initial = 0.0
            stopped += delta / profile['pivot']
        yaw = bearing
        length += meters
        prev = bearing, meters, vmax, reverse, smooth
    if prev:
        transit += straight(length, prev[2], acc, dec, initial, 0.0)
    return dict(travel=transit, rolling=rolling, rotation=stopped), yaw
