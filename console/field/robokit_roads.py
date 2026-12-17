"""Routing on the active SMAP. Occupancy is reconstructed only from persisted, granted edges."""
import heapq
import math
from field.robokit_evidence import require


class Roads:
    def __init__(self, geo, doc, raster):
        self.raster = raster
        self.edges = {(e['from'], e['to']): e for e in geo['edges']}
        require(len(self.edges) == len(geo['edges']), '路线重名')
        self.outgoing = {s: [] for s in geo['stations']}
        for a, b in self.edges:
            self.outgoing[a].append(b)
        self.transit = {
            p['instanceName'] for p in doc['advancedPointList'] if p['className'] == 'LocationMark'
        }
        plugs = {p['instanceName'] for p in doc['advancedPointList'] if p['className'] == 'ChargePoint'}
        self.chargers = [(a, b) for a, b in self.edges if a in plugs and b in self.transit]
        self.zones = {}

    def cells(self, a, b):
        if (a, b) not in self.zones:
            require((a, b) in self.edges, '未决路线与车端地图不一致')
            if len(self.zones) >= 4096:
                self.zones.clear()
            self.zones[a, b] = self.raster([self.edges[a, b]])
        return self.zones[a, b]

    def held(self, job):
        legs = job['legs']
        require(len(legs) == len(job['goals']) and 0 <= job['leg'] < len(legs), '缺少授权路径')
        current = legs[job['leg']]
        require(
            [(s['source_id'], s['id']) for s in job['segments']] == [tuple(x) for x in current], '在车路径与持久授权冲突'
        )
        area = set()
        # A previous leg is retired only after stop, terminal and action checks.
        previous = job['start'] if job['leg'] == 0 else job['goals'][job['leg'] - 1]
        for index in range(job['leg'], len(legs)):
            require(legs[index], '空授权段')
            for a, b in legs[index]:
                require(a == previous, '持久授权不连续')
                area.update(self.cells(a, b))
                previous = b
            require(previous == job['goals'][index], '授权目标冲突')
        return area

    def approach(self, edges, stops, areas, vehicle):
        # Only an explicitly declared stop before the first blocked edge is executable.
        cells = set()
        best = None
        for i, (a, b) in enumerate(edges[:-1], 1):
            cells.update(self.cells(a, b))
            if any(n != vehicle and not cells.isdisjoint(zone) for n, zone in areas.items()):
                break
            if b in stops and b in self.transit:
                best = ([edges[:i]], cells.copy())
        return best

    def alternative(self, start, end, areas, vehicle):
        """Search only free directed edges. Never truncate or replace an in-flight list."""
        distances = {start: 0.0}
        prev = {}
        todo = [(0.0, start)]
        while todo:
            cost, a = heapq.heappop(todo)
            if cost != distances[a]:
                continue
            if a == end:
                edges = []
                area = set()
                while a != start:
                    b = a
                    a = prev[b]
                    area.update(self.cells(a, b))
                    edges.append((a, b))
                if 0 < len(edges) <= 64:
                    return [edges[::-1]], area, cost
                return None
            for b in self.outgoing[a]:
                if b not in self.transit:
                    continue
                alt = cost + self.edges[a, b]['length']
                if alt >= distances.get(b, math.inf):
                    continue
                claim = self.cells(a, b)
                if any(n != vehicle and not claim.isdisjoint(zone) for n, zone in areas.items()):
                    continue
                distances[b] = alt
                prev[b] = a
                heapq.heappush(todo, (alt, b))
        return None
