"""Audit the fixed-release G4 trial from its original review zip or raw energy directory."""
import argparse
import json
import math
from pathlib import Path
from statistics import mean
from zipfile import ZipFile

from energy_trial import MODEL, SCENES, SEEDS, RULE, workload


def audit(read):
    protocol = read('protocol.json')
    if protocol['model'] != vars(MODEL) or protocol['rule'] != RULE:
        raise ValueError('energy protocol differs')
    cases, groups = {}, {}
    for scene in SCENES:
        for seed in SEEDS:
            name = f'{scene}-{seed}'
            raw = read(name+'.json')
            spec, results = raw['input'], raw['results']
            if spec != workload(scene, seed):
                raise ValueError('unexpected input '+name)
            rows = spec['vehicles']
            soc = {}
            for key, row in rows.items():
                soc[key] = row['initial_soc'] - sum(
                    MODEL.burn(empty=.35*d, loaded=.65*d, maneuver=6, waiting=30, lifts=2)
                    for d in row['business_m'][:3])
            release = sorted(r['demand'] for r in rows.values())
            slots, times = [], {}
            for bay, power in spec['bays_kw'].items():
                best = max(soc[n] for n in rows if bay in rows[n]['route_m'])
                dt = (.8-best)*MODEL.capacity_kwh*3600/min(power, MODEL.power_kw)
                if not math.isclose(dt, MODEL.duration(best, .8, power)):
                    raise ValueError('charging curve changed')
                times[bay] = dt
                slots.extend(release[0]+k*dt for k in range(len(rows)))
            starts = sorted(slots)[:len(rows)]
            samples = {'lower_s': [max(0, a-d) for a, d in zip(starts, release)]}
            for arm in ('nearest', 'joint'):
                events = results[arm]['events']
                if sorted(x['vehicle'] for x in events) != sorted(rows):
                    raise ValueError('missing events')
                for x in events:
                    n = x['vehicle']
                    if not (math.isclose(x['soc'], soc[n]) and x['demand_s']==rows[n]['demand']
                            and x['cleared_s'] and x['bay'] in rows[n]['route_m']
                            and math.isclose(x['arrival_soc']+x['energy_kwh']/MODEL.capacity_kwh,.8)
                            and math.isclose(x['wait_s'],x['start_s']-x['demand_s'])):
                        raise ValueError((name,n,arm))
                samples[arm] = [x['start_s']-x['demand_s'] for x in events]
                if mean(samples[arm]) < mean(samples['lower_s'])-1e-7:
                    raise ValueError('bound violated')
            cases[name] = dict(service_s=times, demands=release, ideal=starts, **samples)
            for group in (scene, 'all'):
                for k, v in samples.items():
                    groups.setdefault(group, {}).setdefault(k, []).extend(v)
    summary = {}
    for key, data in groups.items():
        a = {k:mean(v) for k,v in data.items()}
        summary[key] = dict(n=len(data['nearest']), **a, limit=1-a['lower_s']/a['nearest'],
                            gain=1-a['joint']/a['nearest'], threshold_s=.75*a['nearest'])
    return dict(summary=summary, cases=cases)


def run(source):
    if source.is_dir():
        return audit(lambda n:json.loads((source/n).read_bytes()))
    with ZipFile(source) as archive:
        prefix, = [n[:-len('protocol.json')] for n in archive.namelist() if n.endswith('/energy/protocol.json')]
        return audit(lambda n:json.loads(archive.read(prefix+n)))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',type=Path)
    parser.add_argument('output',type=Path)
    args = parser.parse_args()
    result = run(args.source)
    args.output.write_text(json.dumps(result,indent=2))
    print(json.dumps(result['summary'],indent=2))
