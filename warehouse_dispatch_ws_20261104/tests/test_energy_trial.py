import sys
import unittest
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
from energy_trial import workload, replay, compare, SCENES, SEEDS, ARMS


class Trial(unittest.TestCase):
    def test_paired_service_and_energy(self):
        for scene in SCENES:
            for seed in SEEDS:
                spec = workload(scene,seed)
                arms = [replay(spec,a) for a in ARMS]
                for report in arms:
                    self.assertTrue(compare(arms[0]['metric'],report['metric'])['comparable'])
                    for event in report['events']:
                        self.assertAlmostEqual(event['wait_s'],sum(event[k] for k in ('queue_s','approach_s','dock_s')))
                        self.assertGreaterEqual(event['arrival_soc'],.05)
                        self.assertGreater(event['cleared_s'],event['start_s'])

    def test_no_invalid_gain(self):
        spec = workload('crowded',22)
        partial = replay(spec,'joint',window=2000)['metric']
        self.assertIsNone(compare(partial,partial)['gain'])
        full = replay(spec,'nearest')['metric']
        self.assertIsNone(compare(dict(full,mean_wait_s=0),full)['gain'])
