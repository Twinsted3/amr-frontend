"""Handoff from an independently cleared bay to the next real production order."""
from collections import Counter
import time
import uuid
from field.robokit_deployment import soc_limits
from field.robokit_cargo import selected_vehicle, require_dropoff
from field.robokit_policy import business_rank
from field.robokit_site import idle_queue, now
from field.robokit_evidence import load_matches, stationary, require


class DirectDispatch:
    def direct_job(self, head, u, p, states):
        k = head['leg']
        if (
            not self.cfg.get('zoning')
            or not head.get('auto_park')
            or head.get('exchange')
            or head.get('bay_pair')
            or head['kind'] != 'transport'
            or not head.get('dock_steps')
            or head.get('cut')
            or k + 2 != len(head['legs'])
            or head['dock_steps'][k].get('motion') != 'egress'
            or head['spec'].get('work', {}).get('repeats', 1) != 1
            or self.deferred_path
            or head.get('cancel')
            or head.get('change')
            or self.reservations
            or self.road_holds
        ):
            return False
        require_dropoff(head)
        require(
            head['custody'].get('cleared') == head['goals'][k] == p.get('current_station')
            and head['custody'].get('cleared_ns')
            and load_matches(p['fork'])
            and stationary(p)
            and idle_queue(p)
            and all(x == 4 for x in states),
            '工位出口未完成清场',
        )
        jobs = [r for r in self.open_jobs() if r['id'] != head['id']]
        queued = [
            r
            for r in jobs
            if r['state'] == 'queued'
            and selected_vehicle(r) in (None, u.name)
            and (not r.get('onboard') or (
                r['onboard'].get('session') == self.run_id and r['onboard'].get('receipt')
                and not r['onboard'].get('withdrawing')
                and r['onboard']['order']['condition'] == 'delivery'
                and r['onboard']['order']['predecessor'] == head['id']
                and r['onboard']['predecessor_grant'] == head['grant']
            ))
            and not self.qualified(u.name, r['spec'])
            and not r.get('waiting_for')
        ]
        if not queued:
            return False
        clock = time.time()
        priority = lambda row: business_rank(row, clock, self.policy)[0]
        active = {r['id'] for r in jobs}
        job = next((row for row in sorted(queued, key=priority) if self.stock_available(row, active)), None)
        if (
            job is None
            or job['kind'] != 'transport'
            or job.get('exchange')
            or job.get('retired')
            or job['map_id'] != self.mid
            or not self.roster[u.name]['enabled']
            or not self.dock_capable(u.name, job)
        ):
            return False
        try:
            idle, areas = self.occupancy(jobs + [dict(head, state='checking')])
        except (ValueError, OSError):
            return False
        idle[u.name] = p
        released = self.parking_requests(jobs)
        quotes = []
        excluded = Counter()
        winner = None
        # Compare the same alternatives at the actual stop even after an
        # automatic waiting order. A changed winner must first wait for the
        # original vehicle to park and acknowledge withdrawal.
        requested = job['spec'].get('robot') if job.get('onboard') else selected_vehicle(job)
        for name, sample in idle.items():
            if (
                requested not in (None, name)
                or getattr(self, 'order_owners', {}).get(name, job['id']) != job['id']
                or self.qualified(name, job['spec'])
                or not self.dock_capable(name, job)
                or name in self.cycle_next
            ):
                continue
            try:
                initial = sample['current_station']
                vacant = head['spec']['exit'] if name == u.name else initial
                bound = self.workshop_job(
                    job, name, vacant, previous=head['id'] if name == u.name else None, owners=released
                )
                legs, mask, distance, plan = self.planned_route(initial, bound)
                if bound is not job:
                    plan['spec'] = bound['spec']
                    if 'parking_reuse' in bound:
                        plan['parking_reuse'] = bound['parking_reuse']
                candidate = dict(job, **plan)
                if not self.workshop_match(name, candidate['goals'][-1]):
                    continue
                metrics = self.projected(name, candidate, legs, distance)
                if sample['battery_level'] < soc_limits(self).work_reserve + metrics[2] or self.blocking(name, mask, areas):
                    excluded['电量或通道不满足直接接续'] += 1
                    continue
                proposal = self.bid(candidate, name, distance, metrics, sample['battery_level'], False)
                if self.policy['mode'] not in ('distance', 'classic'):
                    self.price_quote(candidate, legs, metrics, proposal)
                quotes.append(proposal)
                if name == u.name:
                    winner = proposal, candidate, legs, mask
            except ValueError as e:
                excluded[str(e)] += 1
        if not winner or winner[0]['score'] > min(row['score'] for row in quotes):
            return False
        proposal, candidate, legs, mask = winner
        # A car already at the stop line must participate in arbitration.
        # Direct pickup is unavailable when it would leapfrog an older or
        # higher-ranked contender for the same corridor.
        earlier = self.earlier_at_gate(job, mask, jobs, clock)
        if earlier:
            head['direct_deferred'] = earlier
            return False
        self.verify_fleet_control(u.name, mask)
        stamp = time.perf_counter_ns()
        candidate.update(
            vehicle=u.name,
            start=p['current_station'],
            leg=0,
            legs=legs,
            grant=uuid.uuid4().hex,
            start_soc=p['battery_level'],
            planned_ns=stamp,
            from_clearance=dict(
                job=head['id'],
                grant=head['grant'],
                map_id=head['map_id'],
                vehicle=u.name,
                station=p['current_station'],
                bay=head['custody']['holder'],
                verified_ns=head['custody']['cleared_ns'],
            ),
        )
        self.check_workshop_grant(candidate, u.name)
        self.priority_text[candidate['id']] = business_rank(candidate, clock, self.policy)[1]
        self.record_selection(candidate, u.name, quotes, excluded)
        candidate['selection']['reason'] += ' · 工位已清场，直接接续'
        candidate['_cleared'] = dict(
            head,
            progress=states,
            successor=job['id'],
            end=now(),
            complete_ns=stamp,
            end_soc=p['battery_level'],
            bypassed_parking=head['goals'][-1],
        )
        self.dispatch_leg(candidate, u)
        return True
