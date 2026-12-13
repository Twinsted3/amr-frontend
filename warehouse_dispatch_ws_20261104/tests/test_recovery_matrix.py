import copy
from test_reliability import Rig


class StationFaults(Rig):
    def profile(self):
        from pathlib import Path
        return Path(__file__).parents[1]/'tools/resources/workcell.json'

    def retained(self,mutations):
        n='v_1'
        s,p=self.s,self.p[n]
        v=s.vehicles[n]
        g=copy.deepcopy(v['grant'])
        self.now+=1.4
        p.advance()
        self.assertTrue(p.state['retired'])
        occupied=s.occupied(n)
        starts=p.state['starts']
        for reason,edit in mutations.items():
            with self.subTest(op=g['op'],stage=g.get('workcell_phase') or g.get('charge_step'),reason=reason):
                m=copy.deepcopy(p.query(s.query(n)))
                edit(m)
                self.assertEqual(s.observe(n,m),[])
                self.assertEqual(s.vehicles[n]['grant']['grant_id'],g['grant_id'])
                self.assertTrue(occupied[0]<=s.occupied(n)[0])
                self.assertEqual(starts,p.state['starts'])
                with self.assertRaises(ValueError):
                    s.observe(n,m)
        self.step()
        self.assertEqual(v['settled'],g['grant_id'])

    @staticmethod
    def faults():
        return dict(generation=lambda m:m.update(generation=-1),
                    refused=lambda m:m.update(phase='rejected',retired=False),
                    stale_boot=lambda m:m.update(origin_boot=0),
                    stop=lambda m:m.update(stopped=False),
                    localization=lambda m:m.update(localized=False),
                    cargo=lambda m:m.update(cargo_known=False),
                    emergency=lambda m:m.update(safety='emergency'),
                    jump=lambda m:m.update(pose=[800.,900.,0.]))

    def test_station_matrix(self):
        self.s.request(dict(type='transport',robot='v_1',id='j',pickup='PICK',dropoff='DROP'))
        self.act('confirm_stock',id='j',station='PICK')
        stages=[]
        for _ in range(60):
            self.step()
            g=self.s.vehicles['v_1']['grant']
            if not g or not g.get('workcell'):
                continue
            stages.append(g['op']+':'+g['workcell_phase'])
            failures=self.faults()
            if g['op'] in ('handling','workcell_action'):
                failures.update(height=lambda m:m['handling_result'].update(joint_position=-1),
                                recognition=lambda m:m['handling_result'].update(recognized=False),
                                docking=lambda m:m['handling_result'].update(docked=False),
                                parent=lambda m:m['handling_result'].update(parent='old'),
                                partial=lambda m:m.pop('handling_result'))
            self.retained(failures)
            if self.s.fleet.jobs['j'].state=='DONE':
                break
        self.assertEqual(stages,['segment:ingress','handling:handling','segment:egress','workcell_action:maneuver'])
        self.assertEqual(self.s.core.traffic['cargo'],{'j':'DROP'})
        self.assertFalse(self.s.fleet.workstations)

    def test_charger_matrix(self):
        self.s.request(dict(type='charge',robot='v_1',goal='CP_A',id='c'))
        stages=[]
        for _ in range(90):
            self.step()
            v=self.s.vehicles['v_1']
            g=v['grant']
            if not g:
                continue
            step=g.get('charge_step')
            if not step:
                self.now+=.2
                self.step(skip=['v_1'])
                self.assertEqual(v['grant'],g)
                continue
            failures=self.faults()
            stages.append(step)
            if step!='depart':
                failures.update(contact=lambda m:m['device'].update(contact=False),
                                device=lambda m:m['device'].update(fault=True),
                                wrong_bay=lambda m:m['device'].update(bay='other'),
                                power=lambda m:m['device'].update(power_kw=1e5),
                                lock=lambda m:m['device'].update(locked=step=='unlock'),
                                missing=lambda m:m.pop('device'))
            if step=='supply':
                failures.update(no_gain=lambda m:m.update(soc=v['charge']['last_soc']),
                                excess=lambda m:m['device'].update(model_seconds=.01))
            if step=='stop':
                failures.update(still_on=lambda m:m['device'].update(charging=True,power_kw=.1))
            self.assertEqual(self.s.fleet.chargers,{'CP_A':'v_1'})
            self.retained(failures)
            if step=='depart':
                break
        self.assertEqual(set(stages),{'dock','start','supply','stop','unlock','depart'})
        self.assertFalse(self.s.fleet.chargers)
        self.assertEqual(self.s.fleet.jobs['c'].state,'DONE')

    def test_contact_loss_during_approach(self):
        self.s.request(dict(type='charge',robot='v_1',goal='CP_A',id='c'))
        self.until(lambda:self.s.vehicles['v_1']['grant'])
        g=self.s.vehicles['v_1']['grant']
        self.assertNotIn('charge_step',g)
        self.now+=1.4
        self.p['v_1'].advance()
        self.now+=30
        self.step(skip=['v_1'])
        self.assertFalse(self.s.fresh('v_1'))
        self.assertEqual(self.s.vehicles['v_1']['grant'],g)
        self.assertEqual(self.s.fleet.chargers,{'CP_A':'v_1'})
        self.until(lambda:self.s.fleet.jobs['c'].state=='DONE')

    def test_late_receipt_requires_fresh_recheck(self):
        self.s.request(dict(type='charge',robot='v_1',goal='CP_A',id='c'))
        self.until(lambda:(self.s.vehicles['v_1']['grant'] or {}).get('charge_step')=='supply')
        v=self.s.vehicles['v_1']
        self.now+=1.4
        self.p['v_1'].advance()
        self.now+=3600
        self.step()
        self.assertFalse(self.s.fresh('v_1'))
        self.assertIsNotNone(v['grant'])
        self.act('recheck',id='c',grant_id=v['grant']['grant_id'])
        self.until(lambda:self.s.fleet.jobs['c'].state=='DONE')


class Boundaries(Rig):
    count=4

    def test_recover_isolated_prefix_and_recheck(self):
        self.s.request(dict(type='move',id='p',goal='DROP_0',robot='v_1'))
        self.step()
        self.act('isolate')
        with self.assertRaises(ValueError):
            self.act('restore_auto')
        self.until(lambda:self.s.vehicles['v_1'].get('verified_at'))
        self.assertEqual(self.s.fleet.jobs['p'].state,'DONE')
        self.step(edit=lambda n,m:m.update(safety='estop') if n=='v_1' else None)
        with self.assertRaises(ValueError):
            self.act('restore_auto')
        self.step()
        self.act('restore_auto')
        self.step()
        self.assertTrue(self.s.fresh('v_1'))

    def test_two_unavailable_four_peers(self):
        for i in (1,2,3,4):
            self.s.request(dict(type='move',id=str(i),goal='DROP_'+str(i-1),robot='v_'+str(i)))
        self.step()
        grants=[self.s.vehicles[n]['grant']['grant_id'] for n in ('v_1','v_2')]
        self.until(lambda:all(self.s.fleet.jobs[i].state=='DONE' for i in ('3','4')),skip=('v_1','v_2'))
        self.assertEqual(grants,[self.s.vehicles[n]['grant']['grant_id'] for n in ('v_1','v_2')])
        self.assertTrue(all(not self.s.fresh(n) for n in ('v_1','v_2')))
