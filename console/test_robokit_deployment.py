"""Offline checks for commissioning plus negative cases. Never connect to a field address."""
import copy
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tools'))
from field.robokit_alignment import fit, overlay
from field.robokit_capabilities import capabilities
from field.robokit_deployment import SiteConfig, SocLimits, draft, workshop_enabled, SURVEY, WORKSHOP
from field.robokit_site import configuration, read_config
from robokit_coil import Workshop, SOURCE
from robokit_commission import form, observation, prepare, revise
from robokit_local import configuration as simulated, rehearsal, check_settings
from sim.robokit_survey import survey_anchors, survey_scan

INPUT = Path(os.environ.get('AMR_COIL_INPUT', SOURCE))


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding='utf8')
    return path


def complete(record):
    record.update(reference='OFFLINE-TEST', checks=dict.fromkeys(record['checks'], True))
    return record


class CommissioningTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.root = Path(temp.name)
        self.addCleanup(temp.cleanup)
        # Catch even an unintended lookup in a validation path.
        for call in ('socket.getaddrinfo', 'socket.create_connection', 'socket.socket'):
            mock = patch(call, side_effect=AssertionError('file validation must not network'))
            mock.start()
            self.addCleanup(mock.stop)

    def check(self, cfg, record):
        return configuration(write(self.root/'test-config.json', cfg), write(self.root/'review.json', record))

    def survey(self):
        req = form('survey')
        row = req['vehicles'][0]
        row.update(id='truck-A', device='test-serial', host='192.0.2.123', model='SFL-CDD20-Y',
                   firmware='3.5.0', min_height=0.085, max_height=1.5, capacity_kg=1750)
        req['warehouse'] = 'A01'
        return prepare(req)

    def test_cannot_turn_loopback_into_field_or_approve_unchecked_config(self):
        cfg, record = self.survey()
        self.assertFalse(cfg['write'] or cfg['allow_motion'])
        with self.assertRaises(ValueError):
            self.check(cfg, record)
        complete(record)
        with self.assertRaises(ValueError):
            configuration(write(self.root/'cfg', cfg))
        with self.assertRaises(ValueError):
            capabilities(cfg['vehicles'][0], 'field')
        site = self.check(cfg, record)
        self.assertFalse(workshop_enabled(type('Survey', (), dict(scope=site.scope, lab=False))))
        self.assertEqual(capabilities(cfg['vehicles'][0], 'field', site).enabled, SURVEY)
        for k, value in [('mode','loopback'), ('warehouse','B'), ('write', True), ('allow_motion', 0)]:
            with self.subTest(k=k), self.assertRaises(ValueError):
                self.check(dict(cfg, **{k: value}), record)
        alternate = copy.deepcopy(cfg)
        alternate['vehicles'][0]['device'] = 'other'
        with self.assertRaises(ValueError):
            self.check(alternate, record)
        for value in [1, False, 'yes']:
            bad = copy.deepcopy(record)
            bad['checks']['emergency_stop'] = value
            with self.assertRaises(ValueError):
                self.check(cfg, bad)

    def test_calibrated_energy_must_preserve_existing_safety_margins(self):
        ok = dict(work_reserve=0.27, charge_reserve=0.04, target=0.95)
        self.assertEqual(SocLimits.read(ok), SocLimits(0.27, 0.04, 0.95))
        for patch in [dict(work_reserve=.19),dict(work_reserve=1),dict(target=.89),
                      dict(target=1.1),dict(target=True),dict(charge_reserve=.27),
                      dict(charge_reserve=.019),dict(work_reserve=None),dict(extra=1)]:
            self.assertRaises(ValueError, SocLimits.read, {**ok, **patch})
        cfg, _ = self.survey()
        self.assertRaises(ValueError, configuration, write(self.root/'cfg',dict(cfg,energy_limits=ok)))

    def test_first_connection_profile_strips_write_permissions_and_extensions(self):
        cfg, _ = self.survey()
        req = dict(cfg, write=True, allow_motion=True, business_orders=True)
        req['vehicles'][0].pop('firmware')
        profile = configuration(write(self.root/'observer', observation(req)))
        self.assertFalse(profile['write'] or profile['allow_motion'])
        self.assertEqual(profile['mode'], 'field')
        self.assertNotIn('business_orders', profile)
        self.assertEqual(set(profile['vehicles'][0]), {'host','base','device','id','model','version'})

    def test_no_downgrade_or_experimental_write(self):
        cfg, record = self.survey()
        for updates in (dict(firmware=' '), dict(features=['multi']), dict(features=['maintenance']),
                        dict(interfaces=['io'], equipment_feedback=True), dict(version=1),
                        dict(host='127.0.0.1'), dict(base=24004), dict(push_id=9301), dict(legacy_scan_udp=True)):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                modified = copy.deepcopy(cfg)
                modified['vehicles'][0].update(updates)
                self.check(modified, complete(draft(modified, 'survey', [])))
        for extra in (dict(reserve=[]), dict(business_orders=True), dict(append_routes=True), dict(zoning={})):
            with self.assertRaises(ValueError):
                changed = {**cfg, **extra}
                self.check(changed, complete(draft(changed, 'survey', [])))
        with self.assertRaises(ValueError):
            self.check(cfg, dict(complete(record), purpose='rehearsal'))
        with self.assertRaises(ValueError):
            self.check(cfg, dict(record, scope='workshop'))
        duplicate = self.root/'duplicate.json'
        duplicate.write_text('{"a":{"feature":false,"feature":true}}', encoding='utf8')
        self.assertRaises(ValueError, read_config, duplicate)

    def test_rehearsal_and_field_approvals_are_disjoint(self):
        cfg = simulated('blank', 34504)
        record = rehearsal(cfg, 'blank', self.root)
        site = self.check(cfg, record)
        self.assertEqual((site.purpose, site.scope), ('rehearsal', 'survey'))
        self.assertEqual(len(site['vehicles']), 1)
        self.assertRaises(ValueError, self.check, cfg, dict(record, purpose='field'))
        self.assertRaises(ValueError, rehearsal, dict(cfg,mode='field'), 'blank', self.root)
        settings = dict(scenario='blank', version=1, http=17017, base=34004, speed=1.5,
                        site_profile=True, exercise_faults=False)
        self.assertEqual(settings, check_settings(settings))
        for values in (dict(charging_strategy='fixed'), dict(equipment='goods'),
                       dict(speed=4), dict(scenario='fleet'), dict(site_profile=1)):
            self.assertRaises(ValueError, check_settings, {**settings, **values})

    def test_rigid_fit_rejects_scale_reflection_and_degenerate_points(self):
        points = survey_anchors()
        for pair in points:
            x, y = pair['scan'].values()
            pair['route'] = dict(x=2-y, y=x-3)
        convert, metrics = fit(points)
        self.assertEqual(convert(4,5), (-3,1))
        self.assertAlmostEqual(metrics['angle_rad'], math.pi/2)
        for factor in [-1, 1.01]:
            copy_ = copy.deepcopy(points)
            for pair in copy_:
                pair['route']['x'] *= factor
            self.assertRaises(ValueError, fit, copy_)
        self.assertRaises(ValueError, fit, points[:2])
        self.assertRaises(ValueError, fit, [points[0]]*3)
        self.assertRaises(ValueError, fit, [dict(scan=dict(x=i,y=i),route=dict(x=i,y=i)) for i in range(3)])


@unittest.skipUnless(INPUT.exists(), '本机缺少已授权的分色图提取文件')
class WorkshopInstallationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workshop = Workshop(INPUT)
        cls.authority = workshop.policy()
        cls.route = workshop.document()
        cls.scan = survey_scan()
        cls.fixture = overlay(cls.scan, cls.route, survey_anchors(), name='coil106', version='1.0.6',
                              purpose='rehearsal', reference='LOOPBACK-ONLY')

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.root = Path(directory.name)
        self.addCleanup(directory.cleanup)
        write(self.root/'demo.smap', self.fixture)
        write(self.root/'zoning.json', self.authority)
        self.cfg = simulated('coil', 34504, self.root)
        self.record = rehearsal(self.cfg, 'coil', self.root)
        for call in ('socket.getaddrinfo', 'socket.create_connection', 'socket.socket'):
            mock = patch(call, side_effect=AssertionError('unexpected network'))
            mock.start()
            self.addCleanup(mock.stop)

    def test_live_mode_parses_only_the_confirmed_inventory_geometry_and_controllers(self):
        # Unroutable documentation addresses and a synthetic 2D test input only.
        req = form('workshop')
        req.update(warehouse='A01', business_orders=True, auto_charge=True, idle_forecast=True,
                   energy_limits=dict(work_reserve=0.25, charge_reserve=0.04, target=0.93),
                   initial_stock=self.authority['initial_stock'],kinematics=self.authority['kinematics'])
        req['vehicles'] = [dict(r, id='fork-'+str(i), device='serial-'+str(i),
                                host=f'192.0.2.{i}', home=self.authority['homes'][r['id']])
                           for i,r in enumerate(self.cfg['vehicles'],1)]
        for row in req['vehicles']:
            row['base'] = 19204
        scan = dict(header=dict(mapName='test',resolution=0.05), normalPosList=[
            dict(x=x,y=y) for x in (-105,215) for y in (-58,38)])
        doc = overlay(scan, self.route, survey_anchors(), name='offline', version='1.0.7',
                      purpose='field', reference='OFFLINE-TEST')
        cfg, record = prepare(req, doc, self.authority)
        self.assertFalse(any(record['checks'].values()))
        site = configuration(write(self.root/'cfg',cfg), write(self.root/'test',complete(record)))
        self.assertEqual(site.purpose, 'field')
        self.assertEqual(site.energy_limits, SocLimits(0.25, 0.04, 0.93))
        self.assertEqual(len(site['vehicles']), 100)
        self.assertEqual(set(site['zoning']['homes']), {r['id'] for r in req['vehicles']})
        self.assertFalse(site['write'] or site['allow_motion'])
        self.assertEqual(capabilities(site['vehicles'][0], 'field', site).enabled, WORKSHOP)
        self.assertNotIn('maintenance', site['vehicles'][0]['features'])
        self.assertNotIn('append_routes', site)
        self.assertRaises(ValueError, configuration, self.root/'cfg')
        self.assertRaises(ValueError, self.record_as_field)

    def record_as_field(self):
        cfg = dict(self.cfg, mode='field')
        SiteConfig(cfg, dict(self.record, configuration=cfg, purpose='field'))

    def test_charging_comparison_stays_on_loopback(self):
        cfg = dict(self.cfg, charging_strategy='fixed')
        record = dict(self.record, configuration=cfg)
        approved = configuration(write(self.root/'cfg', cfg), write(self.root/'review', record))
        self.assertEqual(approved.purpose, 'rehearsal')
        self.assertEqual(approved['charging_strategy'], 'fixed')
        cfg = dict(cfg, mode='field')
        record = dict(record, purpose='field', configuration=cfg)
        self.assertRaisesRegex(ValueError, '对照仅限回环车间', SiteConfig, cfg, record)

    def test_simulated_scan_or_unknown_layers_cannot_be_adopted(self):
        for scan in (self.scan, dict(self.scan,simulation=False,advancedAreaList=[{'key':'restricted'}]),
                     dict(self.scan,simulation=False,normalPosList=[dict(x=0,y=0)]*4)):
            self.assertRaises(ValueError, overlay, scan, self.route, survey_anchors(),
                              name='a', version='2', purpose='field', reference='offline')

    def test_bad_approval_has_no_fallback(self):
        for k in ('append_routes', 'reserve', 'charging_strategy'):
            modified = dict(self.cfg, **{k:True})
            self.assertRaises(ValueError, SiteConfig, modified, dict(self.record,configuration=modified))
        for what in ['home','stock','heading','map','scan','capability','obstacle','forklift']:
            with self.subTest(what=what), self.assertRaises(ValueError):
                record = copy.deepcopy(self.record)
                cfg = record['configuration']
                z = cfg['zoning']
                doc = record['maps'][0]
                if what == 'home':
                    z['homes']['V2'] = z['homes']['V1']
                elif what == 'stock':
                    z['initial_stock']['B0'] = 999
                elif what == 'heading':
                    doc['advancedPointList'][0]['dir'] = 0.6
                elif what == 'scan':
                    doc['survey']['anchors'][0]['scan']['x'] += 3
                elif what == 'obstacle':
                    doc['normalPosList'][0] = dict(x=0,y=0)
                elif what == 'forklift':
                    cfg['vehicles'][0]['model'] = 'unknown'
                elif what == 'map':
                    doc['advancedCurveList'][0]['startPos']['pos']['x'] += 1
                else:
                    cfg['vehicles'][0]['features'].remove('automatic_charge')
                SiteConfig(cfg, record)

    def test_revision_cannot_modify_live_approval_or_omit_workcells(self):
        site = SiteConfig(self.cfg,self.record)
        site.approved_map(self.fixture)
        changed = copy.deepcopy(self.fixture)
        changed['header']['mapName'] = 'revised'
        changed['navigation'] = dict(route_buffer=2.5)
        pending = revise(site, changed)
        self.assertRaises(ValueError, site.approved_map, changed)
        self.assertRaises(ValueError, SiteConfig,self.cfg,pending)
        self.assertEqual(list(site.maps), ['coil106'])
        self.assertEqual(len(pending['maps']), 2)
        changed['navigation']['route_buffer'] = 0.2
        self.assertRaises(ValueError, revise, site, changed)
        forged = copy.deepcopy(self.fixture)
        forged['normalPosList'][0]['x'] += 0.1
        self.assertRaises(ValueError, site.approved_map, forged)
