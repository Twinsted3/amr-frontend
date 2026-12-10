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

