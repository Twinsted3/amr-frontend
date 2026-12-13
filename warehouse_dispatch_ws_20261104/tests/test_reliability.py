import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from candidate_fleet_probe import prepare
from warehouse_sim.durable_dispatch import DurabilityError
from warehouse_sim.fleet_execution import FleetExecution
from warehouse_sim.virtual_peer import VirtualPeer


class Rig(unittest.TestCase):
    count = 2

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.cfg = self.profile()
        self.now = 100.
        self.s = self.open()
        self.addCleanup(lambda:self.s.close())
        self.p = {n:self.peer(n) for n in self.s.homes}
        self.addCleanup(lambda:[p.close() for p in self.p.values()])
        self.step()

    def profile(self):
        return prepare(self.d/'scene',self.count)

    def open(self):
        return FleetExecution(self.cfg,self.d/'ledger',lambda:self.now)

    def peer(self,n):
        return VirtualPeer(n,self.cfg,self.d/n,lambda:self.now)

    def step(self,skip=(),edit=lambda n,m:None):
        self.now += .25
        for n,p in self.p.items():
            if n in skip:
                continue
            p.advance()
            m = json.loads(json.dumps(p.query(self.s.query(n))))
            edit(n,m)
            for env in self.s.observe(n,m):
                p.accept(json.loads(json.dumps(env)))

    def until(self,check,**options):
        for _ in range(120):
            self.step(**options)
            if check():
                return
        self.fail(str([(k,v.get('station'),v.get('reason'),v.get('blockers')) for k,v in self.s.vehicles.items()])+
                  str(self.s.snapshot()['jobs'])[-500:])

    def act(self,op,**args):
        return self.s.request(dict(operation=op,robot='v_1',operator='lab',reason='exercise',
                                   evidence='virtual inspection',**args))

    def restart(self,n='v_1'):
        self.s.close()
        self.s = self.open()
        self.p[n].close()
        self.p[n] = self.peer(n)


class Recovery(Rig):
    def test_switch(self):
        self.act('take_manual')
        self.step()
        self.assertEqual(self.p['v_1'].state['control'],'none')
        self.step()
        self.assertEqual(self.p['v_1'].state['control'],'manual')
        self.assertFalse(self.s.fresh('v_1'))
        self.act('restore_auto')
        self.step()
        self.step()
        self.assertTrue(self.s.fresh('v_1'))
        self.assertTrue(any(e['event']=='operator_action' for e in self.s.fleet.events))

    def test_fault_and_independent_work(self):
        self.s.request(dict(id='run',robot='v_2',type='move',goal='DROP_1'))
        self.until(lambda:self.s.fleet.jobs['run'].state=='DONE',
                   edit=lambda n,m:m.update(fault=True) if n=='v_1' else None)
        self.assertFalse(self.s.fresh('v_1'))
        self.assertIn('v_1',self.s.snapshot()['health']['protected'])

    def test_offline(self):
        self.s.request(dict(id='run',robot='v_1',type='move',goal='DROP_0'))
        self.step()
        v = self.s.vehicles['v_1']
        cells = self.s.occupied('v_1')
        self.now += 3600
        self.s.request(dict(operation='cancel',id='run'))
        self.step(skip=['v_1'])
        self.assertIsNotNone(v['grant'])
        self.assertEqual(self.s.occupied('v_1'),cells)
        self.assertFalse(self.s.fresh('v_1'))

    def transport(self):
        self.s.request(dict(id='load',type='transport',robot='v_1',pickup='DROP_0',dropoff='DROP_3'))
        self.s.request(dict(operation='confirm_stock',id='load',station='DROP_0'))
        return self.s.fleet.jobs['load']

    def pause(self):
        self.s.request(dict(operation='pause',id='load'))
        self.until(lambda:self.s.vehicles['v_1'].get('paused_at_stop'))

    def test_empty(self):
        j = self.transport()
        self.until(lambda:self.s.vehicles['v_1']['grant'])
        self.pause()
        self.act('transfer',id='load')
        self.assertEqual(j.transfer_from,'v_1')
        self.assertEqual(self.s.core.traffic['cargo']['load'],'DROP_0')
        self.s.request(dict(type='move',robot='v_1',goal='HOME_0',id='park'))
        self.until(lambda:j.state=='DONE')
        self.assertEqual(j.robot,'v_2')

    def test_loaded(self):
        j = self.transport()
        self.until(lambda:j.loaded)
        self.pause()
        with self.assertRaises(ValueError):
            self.act('transfer',id='load')
        self.act('handoff',id='load',bay='DROP_2',clearance='HOME_2')
        self.until(lambda:self.s.core.traffic['cargo']['load']=='DROP_2')
        self.restart()
        self.until(lambda:self.s.fleet.jobs['load'].state=='DONE')
        self.assertEqual(self.s.fleet.jobs['load'].robot,'v_2')
        self.assertEqual(self.s.core.traffic['cargo'],{'load':'DROP_3'})
        self.assertFalse(any(p.state.get('cargo_id') for p in self.p.values()))

    def test_handoff_after_last_loaded_segment(self):
        j = self.transport()
        self.until(lambda:j.loaded and self.s.vehicles['v_1']['grant'])
        self.pause()
        self.assertEqual(self.s.vehicles['v_1']['station'],'DROP_3')
        self.act('handoff',id='load',bay='DROP_2',clearance='HOME_0')
        self.assertIn('DROP_3',self.s.fleet.workstations)
        self.until(lambda:j.state=='DONE')
        self.assertEqual(j.robot,'v_2')
        self.assertEqual(self.s.core.traffic['cargo'],{'load':'DROP_3'})

    def test_storage_faults(self):
        self.s.core.journal.db.execute('PRAGMA query_only=ON')
        with self.assertRaises(DurabilityError):
            self.act('isolate')
        self.assertTrue(self.s.core.failed)
        self.assertFalse(self.s.vehicles['v_1'].get('isolated'))
        self.restart()
        self.step()
        self.assertFalse(self.s.core.fenced)
        db = self.s.core.journal.db
        db.execute('PRAGMA max_page_count='+str(db.execute('PRAGMA page_count').fetchone()[0]))
        with self.assertRaises(DurabilityError) as cm:
            self.s.core.apply(lambda:(self.s.event('huge','v_1',data='x'*500000),[],[]))
        self.assertEqual(cm.exception.__cause__.sqlite_errorcode,sqlite3.SQLITE_FULL)
        self.assertTrue(self.s.core.failed)
