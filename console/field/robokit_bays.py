"""Pair two disjoint work areas while serializing a shared, as yet unissued empty return.

A future exit is protected against all other applicants. No controller sees
a departure from a dropoff until the other car has cleared that return.
"""
import time
import uuid

from field.robokit_cargo import tag_matches
from field.robokit_evidence import (
    check_permits,
    load_matches,
    matching_position,
    require,
    stationary,
    statuses,
)
from field.robokit_policy import business_rank
from field.robokit_roads import CellMask
from field.robokit_site import idle_queue


def pairable(job):
    steps = job.get('dock_steps', ())
    return bool(
        job.get('kind') == 'transport'
        and job.get('auto_park')
        and not any(
            job.get(k)
            for k in (
                'bay_pair',
                'dependency',
                'next_job',
                'exchange',
                'retired',
                'interruption',
                'cut',
                'change',
                'cancel',
                'yield_order',
                'from_clearance',
                'blocked_send',
                'cycle_pallet',
            )
        )
        and not job['spec'].get('additional')
        and job['spec'].get('work', {}).get('repeats', 1) == 1
        and len(steps) == len(job['legs']) == len(job['goals'])
        and len(steps) >= 6
        and [p['stage'] for p in steps[-3:]] == ['dropoff', 'exit', 'exit']
        and steps[-2].get('motion') == 'egress'
        and steps[-3].get('motion') == 'ingress'
        and job['goals'][-3] == job['spec']['target']
        and job['goals'][-1] == job['spec']['exit']
    )


def reserve_pair(jobs, areas, roads):
    """Overlay protected but unissued returns only for *other* contenders.

    Movement permissions are checked separately using Roads.held. The union
    in areas is used for the usual candidate checks, including idle relocation
    and any other traffic. Never expose a reserved cell to a third vehicle.
    """
    held = {j['id']: j for j in jobs if j.get('vehicle') and j.get('bay_pair')}
    for j in held.values():
        stamp = j['bay_pair']
        if stamp.get('released_ns'):
            continue
        owner = j['vehicle']
        peer = held.get(stamp['other'])
        mate = None
        if peer:
            p = peer['bay_pair']
            require(
                stamp['id'] == p['id']
                and p['other'] == j['id']
                and stamp['other_grant'] == peer['grant']
                and p['other_grant'] == j['grant']
                and stamp['other_car'] == peer['vehicle']
                and p['other_car'] == owner
                and peer['map_id'] == j['map_id']
                and peer['vehicle'] != owner,
                '并行工位的双方授权不一致',
            )
            mate = peer['vehicle']
        future = CellMask.combine(roads.cells(a, b) for a, b in j['legs'][-1])
        require(
            all(n in (owner, mate) or future.isdisjoint(area) for n, area in areas.items()), '受保护的工位出口被第三车占用'
        )
        if mate:
            future = CellMask(future.difference(areas[mate]))
        areas[owner] = CellMask.combine((areas[owner], future))


class BayInterlock:

    def independent_transfers(self, a, b):
        stations, tags = set(), set()
        for row in (a, b):
            movements = row.get('stock_moves', ())
            if len(movements) != 1 or len(movements[0]) != 3 or row.get('rotation_id'):
                return False
            source, target, tag = movements[0]
            if (
                not tag
                or tag in tags
                or source == target
                or (source, target) != (row['spec'].get('pickup'), row['spec']['target'])
                or not stations.isdisjoint((source, target))
                or any(
                    not self.workshop_match(row['vehicle'], n) for n in (source, target, row['spec']['exit'])
                )
                or any(n in row.get('stock_after', ()) for n in (a['id'], b['id']))
            ):
                return False
            stations.update((source, target))
            tags.add(tag)
        return a['vehicle'] != b['vehicle'] and a['goals'][-1] != b['goals'][-1]

    def pair_candidate(self, j, jobs, areas, blockers, claim):
        if (
            not self.lab
            or not self.cfg.get('zoning')
            or self.controls['zones']
            or self.barrier_cells
            or self.reservations
            or self.deferred_path
            or len(blockers) != 1
            or not pairable(j)
            or j['state'] != 'awaiting_road'
            or j['leg'] != 0
            or not j.get('approach_receipt')
            or j['dock_steps'][1].get('motion') != 'approach'
            or j['dock_steps'][2]['stage'] != 'pickup'
        ):
            return
        a = next((r for r in jobs if r.get('vehicle') == blockers[0]), None)
        if (
            not a
            or a['state'] != 'executing'
            or a['vehicle'] in self.busy
            or not pairable(a)
            or a['map_id'] != self.mid
            or j['map_id'] != self.mid
            or a['dock_steps'][a['leg']]['stage'] not in ('pickup', 'travel', 'dropoff')
            or a['leg'] > len(a['legs']) - 3
            or a.get('bay_stop')
            or a.get('rotation_id')
            or j.get('rotation_id')
            or not a.get('progress')
            or 2 not in a['progress']
        ):
            return
        groups = self.cfg['zoning']['stations']
        colors = {groups[r['spec']['target']][0] for r in (j, a)}
        if len(colors) == 1 and colors <= {'B', 'Y', 'G'}:
            # A single colour may have multiple disjoint workcells but a
            # common empty return. Never overlap the same pallet or bay.
            if not self.independent_transfers(a, j):
                return
        elif colors != {'B', 'Y'}:
            return
        for peer in jobs:
            if peer.get('bay_pair'):
                held = areas.get(peer.get('vehicle'))
                if not held or not held.isdisjoint(claim) or not held.isdisjoint(areas[a['vehicle']]):
                    return
        # The running car must already be off the entire second route.
        # Its current pickup, loaded travel, dropoff, egress and parking
        # remain exclusive. The second car's post-entry work must also
        # clear the first car's later return without needing a third grant.
        roads = self.roads()
        active = CellMask.combine(
            (self.route_area(a['legs'][a['leg'] : -1]), roads.stop_cells(a['goals'][-1]))
        )
        tail = self.route_area([a['legs'][-1]])
        next_area = CellMask.combine((self.route_area(j['legs'][2:-1]), roads.stop_cells(j['goals'][-1])))
        if (
            not active.isdisjoint(claim)
            or not tail.isdisjoint(next_area)
            or tail.isdisjoint(claim)
            or len(colors) == 1
            and tail.isdisjoint(self.route_area([j['legs'][-1]]))
            or not active.issubset(areas[a['vehicle']])
            or not tail.issubset(areas[a['vehicle']])
        ):
            return
        return a

    def bind_bays(self, a, b, areas, claim):
        stamp = time.perf_counter_ns()
        pair = uuid.uuid4().hex
        for j, other in ((a, b), (b, a)):
            j['bay_pair'] = dict(
                id=pair,
                job=j['id'],
                vehicle=j['vehicle'],
                grant=j['grant'],
                map_id=self.mid,
                other=other['id'],
                other_car=other['vehicle'],
                other_grant=other['grant'],
                station=j['goals'][-3],
                turn=j['goals'][-2],
                park=j['goals'][-1],
                paired_ns=stamp,
                entry=b['id'],
                path=[list(edge) for edge in j['legs'][-1]],
            )
        # This update and the entering car's first permission past its
        # waiting line must be durable in one transaction.
        b['_bay_owner'] = a
        areas[a['vehicle']] = CellMask(areas[a['vehicle']].difference(claim))

    def stop_unloaded(self, j, u, p, states):
        proof = j['bay_pair']
        require(
            j['leg'] == len(j['legs']) - 3
            and j['goals'][j['leg']] == proof['station']
            and not proof.get('released_ns')
            and not j.get('bay_stop')
            and j['custody'].get('state') == 'at_station'
            and j['custody']['grant'] == j['grant']
            and j['custody']['holder'] == proof['station']
            and j['custody']['tag'] == j['cargo_tag']
            and all(s == 4 for s in states)
            and idle_queue(p)
            and load_matches(p.get('fork')),
            '须先确认托盘、卸货回读及工位内停稳',
        )
        self.save(
            j,
            'awaiting_road',
            '卸货已核实，在工位内等待出口放行',
            progress=states,
            bay_stop=dict(
                ns=time.perf_counter_ns(),
                grant=j['grant'],
                vehicle=u.name,
                map_id=self.mid,
                station=proof['station'],
                ids=[s['task_id'] for s in j['segments']],
                push=p['create_on'],
            ),
        )

    def verify_bay_stop(self, j, u, p, *, active=False):
        proof = j['bay_pair']
        stop = j['bay_stop']
        node = stop['station']
        require(
            j['leg'] == len(j['legs']) - 3
            and not proof.get('released_ns')
            and node == proof['station'] == j['goals'][j['leg']] == j['custody']['holder']
            and j['custody']['state'] == 'at_station'
            and j['custody']['grant'] == stop['grant'] == j['grant']
            and not j['custody'].get('cleared_ns')
            and j['custody']['tag'] == j['cargo_tag']
            and stop['map_id'] == self.mid
            and stop['vehicle'] == u.name == j['vehicle']
            and stop['ids'] == [s['task_id'] for s in j['segments']]
            and j['progress'] == [4] * len(stop['ids'])
            and statuses(p).get(stop['ids'][-1]) == 4
            and self.at(p, node)
            and idle_queue(p)
            and stationary(p)
            and load_matches(p.get('fork')),
            '并行作业等出口时原段、货态或停车反馈不一致',
        )
        check_permits(p)
        if active:
            u.guard(loaded=False, reserve_soc=j['reserve_soc'])
            self.check_intent(j, j['leg'], j['segments'])
            self.verify_map(u, p)
            self.verify_active(u)
            self.verify_roads(u)
            self.verify_obstacles(j, u)
            actual = u.wire.call(1004)
            require(
                matching_position(p, actual)
                and self.at(actual, node)
                and stationary(u.wire.call(1005))
                and load_matches(u.wire.call(1028))
                and tag_matches(u.wire.call(1015).get('rfids'), [])
                and all(x == 4 for x in self.read_segments(u, j, p)),
                '空载退出前双重回读未通过',
            )
            self.check_dock_pose(j, p, actual)
            self.bin_state(u, node, True)

    def release_bays(self, jobs, areas, waits):
        waiting = [
            j
            for j in jobs
            if j.get('bay_stop') and not j['bay_pair'].get('released_ns') and j['state'] == 'awaiting_road'
        ]
        if not waiting:
            return
        clock = time.time()
        for j in sorted(
            waiting, key=lambda j: (business_rank(j, clock, self.policy)[0][:2], j['bay_stop']['ns'])
        ):
            name = j['vehicle']
            proof = j['bay_pair']
            # Only a recorded partner can carry part of the unissued exit
            # reservation. Check its actual current permit before reallocating.
            actual = areas.copy()
            peer = next((r for r in jobs if r['id'] == proof['other']), None)
            if peer:
                require(
                    peer['vehicle'] == proof['other_car']
                    and peer['grant'] == proof['other_grant']
                    and peer['bay_pair']['id'] == proof['id'],
                    '并行作业接续身份错误',
                )
                actual[peer['vehicle']] = self.combined_hold(peer)
            claim = self.route_area(j['legs'][-2:])
            blockers = self.blocking(name, claim, actual)
            if blockers:
                waits[name] = dict(blockers=blockers, job=j['id'])
                self.waiting[j['id']] = '托盘已卸，保留工位，等候 ' + ','.join(blockers) + ' 通过出口'
                continue
            u = self.units[name]
            self.verify_bay_stop(j, u, u.observe(), active=True)
            self.verify_fleet_control(name, claim)
            proof['released_ns'] = time.perf_counter_ns()
            proof['cleared_by'] = peer['leg'] if peer else 'terminal'
            j.setdefault('completed_legs', []).append(j['segments'])
            j['leg'] += 1
            areas[name] = claim
            if peer:
                areas[peer['vehicle']] = CellMask(areas[peer['vehicle']].difference(claim))
            self.dispatch_leg(j, u)
