from concurrent.futures import Future
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import sys
WS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(WS/'tools'),str(WS/'src/warehouse_sim'),str(WS.parent)]
from candidate_fleet_probe import prepare
from warehouse_sim.fleet_execution import FleetExecution
from warehouse_sim.plan_worker import PlanWorker, initialize, calculate
from warehouse_sim.rolling_plan import RollingPolicy, plan_jobs


class PlanWindowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.service = FleetExecution(prepare(root/'scene'),root/'db',lambda:100.)
        self.addCleanup(self.service.close)
        self.fleet = self.service.fleet
        for n, home in self.service.homes.items():
            self.fleet.update(n,home,.9,100.)

    def order(self, key, goal, **fields):
        return self.fleet.submit(dict(type='move',id=key,goal=goal,**fields),100.)

    def test_stale_proposal_cannot_bind_failed_vehicle_or_changed_task(self):
        worker = object.__new__(PlanWorker)
        worker.pool = Mock()
        worker.pending = None
        worker.rejected = 0
        initialize(self.fleet.graph)
        for i,change in enumerate(('soc','task','closure')):
            self.fleet.update('v_1','HOME_0',.9,100.)
            job=self.order(f'x{i}','DROP_0',robot='v_1')
            pending=Future()
            worker.pool.submit.return_value=pending
            worker.start(self.fleet,[job],100.,set())
            _,snapshot,ids,now,absent=worker.pool.submit.call_args.args
            pending.set_result(calculate(snapshot,ids,now,absent))
            if change=='soc':
                self.fleet.robots['v_1'].soc=.03
            elif change=='task':
                self.fleet.cancel(job.id)
            else:
                self.fleet.set_dispatch_closures([next(iter(self.fleet.graph.edges))])
            worker.collect(self.fleet,set(),set())
            self.assertIsNone(job.next_robot)

    def test_incompatible_near_vehicle_and_accumulated_energy(self):
        self.fleet.robots['v_2'].model='rare'
        rare=self.order('rare','DROP_0',requirements={'models':['rare']})
        plan_jobs(self.fleet,[rare],100.,set(),RollingPolicy(top_k=1))
        self.assertEqual(rare.next_robot,'v_2')
        r=self.fleet.robots['v_1']
        r.soc=.45
        r.performance={'empty_soc_per_m':.005}
        orders=[self.order(str(i),goal,robot='v_1') for i,goal in enumerate(['DROP_0','HOME_0','DROP_0','HOME_0','DROP_0'])]
        plan_jobs(self.fleet,orders,100.,set(),RollingPolicy(depth=5,freeze_s=0,append_only=True))
        self.assertLess(sum(bool(j.next_robot) for j in orders),5)
        self.assertTrue(any(j.admission.get('reasons',{}).get('energy') for j in orders))

