"""Repeatable longitudinal errors for the independent workshop fixture only."""
import math
import re

# Simulation assumption. Final fork alignment is checked in addition to the
# installed workcell's arrival envelope. Neither value changes the server.
ALIGNMENT_LIMIT_M = 0.010
CREEP_MPS = 0.030


def deviations(items, count=100):
    result = {}
    for item in items:
        match = re.fullmatch(r'(V[1-9][0-9]{0,2})=(-?[0-9]{1,3}(?:\.[0-9]{1,3})?)', item)
        if not match or int(match[1][1:]) > count or match[1] in result or abs(float(match[2])) > 150:
            raise ValueError('按车指定不重复的纵向误差，例如 V1=-12.5，允许 -150 至 150 毫米')
        result[match[1]] = float(match[2]) / 1000
    return result


def offset(peer, node, error):
    x, y = peer.points[node]
    angle = peer.angles[node]
    return x + math.cos(angle) * error, y + math.sin(angle) * error


def misaligned(peer, segment, limit):
    key = segment['id']
    cell = peer.docks[key]
    distance = math.dist((peer.x, peer.y), peer.points[key])
    yaw = abs(math.remainder(peer.angle - peer.angles[key], math.tau))
    return distance > min(limit, cell['position_m']) + 1e-9 or yaw > cell['heading_rad']


def fine_position(peer, segment, dt):
    """Move the physical reference point at creep speed. Restart uses the remaining displacement."""
    x, y = offset(peer, segment['id'], peer.alignment_error)
    length = math.dist((peer.x, peer.y), (x, y))
    if length > 1e-9:
        distance = min(length, dt * CREEP_MPS)
        dx, dy = x - peer.x, y - peer.y
        peer.x += dx * distance / length
        peer.y += dy * distance / length
        peer.equipment.distance += distance
        peer.soc = max(0.0, peer.soc - distance * (0.00055 if peer.load else 0.0004))
        dt -= distance / CREEP_MPS
        if distance < length:
            peer.linear_speed = math.copysign(
                CREEP_MPS, dx * math.cos(peer.angle) + dy * math.sin(peer.angle)
            )
            return None
    peer.x, peer.y = x, y
    peer.linear_speed = 0.0
    peer.trace_motion('alignment-measured', segment)
    if misaligned(peer, segment, ALIGNMENT_LIMIT_M):
        peer.fail_segment('alignment-out-of-range')
        return None
    peer.stage('settling', max(0.15, peer.docks[segment['id']].get('service_s', 8.0)))
    return max(0.0, dt)
