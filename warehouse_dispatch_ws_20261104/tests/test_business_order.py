import unittest

import test_candidate_fleet as fixture


class BusinessOrders(unittest.TestCase):
    setUp = fixture.CandidateTests.setUp
    sample = fixture.CandidateTests.sample
    send = fixture.CandidateTests.send
    cycle = fixture.CandidateTests.cycle

    def submit(self, key, goal, **extras):
        return self.service.request(dict(type='move', id=key, robot='v_1', goal=goal, **extras))

    def test_busy_vehicle_accepts_successors_but_never_starts_two_actions(self):
        self.submit('active', 'DROP_0')
        self.send('v_1')
        original = self.service.vehicles['v_1']['grant']['grant_id']
        self.service.request(dict(operation='submit_batch', tasks=[
            dict(id='next', type='move', robot='v_1', goal='HOME_0'),
            dict(id='last', type='move', robot='v_1', goal='DROP_0')]))
        self.submit('next', 'HOME_0')
        for _ in range(4):
            self.cycle()
        self.assertEqual(set(self.peers['v_1'].state['orders'].values()), {'next','last'})
        self.assertEqual(self.peers['v_1'].state['starts'], 1)
        self.assertEqual(self.service.vehicles['v_1']['grant']['grant_id'], original)
        self.service.request(dict(operation='cancel', id='last'))
        for _ in range(3):
            self.cycle()
        self.assertEqual(self.service.fleet.jobs['last'].state, 'CANCELLED')
        self.assertEqual(set(self.peers['v_1'].state['orders'].values()), {'next'})
        self.service.close()
        from warehouse_sim.fleet_execution import FleetExecution
        self.service = FleetExecution(self.profile, self.root/'ledger', lambda: self.now)
        for _ in range(45):
            self.now += .15
            self.cycle()
        self.assertEqual(self.service.fleet.jobs['next'].state, 'DONE')
        self.assertEqual(self.peers['v_1'].state['starts'], 2)
        self.assertEqual(self.peers['v_1'].state['orders'], {})

    def test_peer_requires_station_barrier_release_on_fresh_motion(self):
        self.service.request(dict(type='move',id='a',robot='v_1',goal='DROP_1'))
        self.service.request(dict(type='move',id='b',robot='v_2',goal='DROP_0'))
        self.cycle()
        token=self.peers['v_2'].state.get('station_hold')
        self.assertTrue(token)
        for _ in range(30):
            self.now+=.15
            self.peers['v_1'].advance()
            self.send('v_1')
            self.peers['v_2'].advance()
            for env in self.send('v_2',deliver=False):
                if env['command']['op']=='segment':
                    self.assertEqual(env['command']['release_hold'],token)
                    altered=dict(env,command={k:v for k,v in env['command'].items() if k!='release_hold'})
                    with self.assertRaises(ValueError):
                        self.peers['v_2'].accept(altered)
                    self.peers['v_2'].accept(env)
                    self.assertIsNone(self.peers['v_2'].state['station_hold'])
                    return
                self.peers['v_2'].accept(env)
        self.fail('no released segment')

    def test_active_pause_waits_for_clearance_before_resume(self):
        self.service.request(dict(id='carry',type='transport',robot='v_1',pickup='HOME_0',dropoff='DROP_0'))
        self.service.request(dict(operation='confirm_stock',id='carry',station='HOME_0'))
        for _ in range(8):
            self.now += .15
            self.cycle()
            if self.service.vehicles['v_1']['grant']:
                break
        grant = self.service.vehicles['v_1']['grant']
        self.assertIsNotNone(grant)
        self.service.request(dict(operation='pause',id='carry'))
        with self.assertRaises(ValueError):
            self.service.request(dict(operation='resume',id='carry'))
        for _ in range(20):
            self.now += .15
            self.cycle()
        self.assertTrue(self.service.vehicles['v_1']['paused_at_stop'])
        self.assertIsNone(self.service.vehicles['v_1']['grant'])
        self.service.request(dict(operation='resume',id='carry'))
        for _ in range(70):
            self.now += .15
            self.cycle()
        self.assertEqual(self.service.fleet.jobs['carry'].state,'DONE')
        self.assertEqual(self.service.core.traffic['cargo']['carry'],'DROP_0')

    def test_paused_and_replaced_plan_revalidates_batch_atomically(self):
        self.submit('a','DROP_0')
        self.service.request(dict(operation='pause', id='a'))
        self.assertFalse(self.service.fleet.jobs['a'].next_robot)
        self.service.request(dict(operation='resume', id='a'))
        with self.assertRaises(ValueError):
            self.service.request(dict(operation='submit_batch', tasks=[
                dict(id='new',type='move',goal='HOME_0'),dict(id='a',type='move',goal='HOME_0')]))
        self.assertNotIn('new',self.service.fleet.jobs)
        self.service.request(dict(operation='update', id='a', expected=['move',['DROP_0'],0],
                                  task=dict(id='a',type='move',goal='HOME_0')))
        self.assertEqual(self.service.fleet.jobs['a'].goals, ['HOME_0'])

