import json
from g5_scene import scene
from test_reliability import Rig


class MapTest(Rig):
    def profile(self):
        return scene(self.d/'lab')

    def spec(self):
        return json.loads((self.cfg.parent/'v2.json').read_text())

    def begin(self):
        self.act('map_save',expected=1,**self.spec())
        self.act('map_apply',expected=1,version=2)
        with self.assertRaises(ValueError):
            self.s.request(dict(type='move',id='x',goal='ARC'))

    def test_route_binding_and_restore(self):
        self.begin()
        self.step()
        stale = self.s.query('v_1')
        self.step()
        self.step()
        self.assertEqual(self.s.version,2)
        self.assertFalse(self.s.core.fenced)
        self.restart()
        self.step()
        self.assertEqual(self.s.version,2)
        self.assertEqual(self.s.graph.workcells['PICK'].fork_height('pickup'),.265)
        self.assertAlmostEqual(self.s.fleet.charger_rate('CP_A'),.00008)
        self.act('map_rollback',expected=2,version=1)
        for _ in range(3):
            self.step()
        self.assertEqual(self.s.version,1)
        self.assertFalse(self.p['v_1'].query(stale)['map_ack']['ok'])
        self.assertEqual(self.p['v_1'].version,1)

    def test_reject_and_partial_rollback(self):
        self.begin()
        self.step(edit=lambda n,m:m['map_ack'].update(ok=False) if n=='v_3' else None)
        self.step(skip=['v_3'])
        self.assertEqual(self.s.snapshot()['map_change']['phase'],'rollback')
        self.step()
        self.step()
        self.assertEqual(self.s.version,1)
        self.begin_again()

    def begin_again(self):
        self.act('map_apply',expected=1,version=2)
        self.step()
        self.step(edit=lambda n,m:m.update(localized=False) if n=='v_2' else None)
        self.step(edit=lambda n,m:m['map_ack'].update(ok=False) if n=='v_1' else None)
        with self.assertRaises(ValueError):
            self.s.request(dict(type='move',id='blocked',goal='ARC'))
        self.step()
        self.step()
        self.assertEqual({p.version for p in self.p.values()},{1})

    def test_server_restart_with_divergent_peers(self):
        self.begin()
        self.step()
        self.step(skip=['v_3','v_4'])
        self.assertEqual({p.version for p in self.p.values()},{1,2})
        self.restart()
        self.step()
        self.step()
        self.assertEqual({p.version for p in self.p.values()},{1})
        self.assertFalse(self.s.core.fenced)

    def test_reject_invalid(self):
        for alter in (lambda d:d['advancedPointList'].pop(0),
                      lambda d:d['header'].update(resolution=.11),
                      lambda d:d['advancedCurveList'].clear(),
                      lambda d:d['advancedPointList'][2]['workcell'].update(map_version='7'),
                      lambda d:d['advancedPointList'][0]['pos'].update(x=1000)):
            spec=self.spec()
            alter(spec['document'])
            with self.assertRaises((ValueError,KeyError)):
                self.act('map_save',expected=1,**spec)
        spec=self.spec()
        spec['chargers']['CP_A']['models']=['unavailable']
        with self.assertRaises(ValueError):
            self.act('map_save',expected=1,**spec)
        self.s.request(dict(id='active',type='move',robot='v_1',goal='ARC'))
        self.step()
        with self.assertRaises(ValueError):
            self.act('map_save',expected=1,**self.spec())

    def test_four_peer_lab_has_energy_exits(self):
        self.begin()
        for _ in range(3):
            self.step()
        for i in (3,4):
            self.s.request(dict(id=str(i),robot=f'v_{i}',type='move',goal=f'RESERVE_{i}'))
        self.until(lambda:all(j.state=='DONE' for j in self.s.fleet.jobs.values()))
