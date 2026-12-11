"""Measured output and missing decisions per distinct waiter episode and closed cycle (one localhost run)."""
import argparse
import json
from pathlib import Path
import sqlite3

from dispatch_response_report import dist


def report(scene, paths, cycle_origin='unknown'):
    db = scene/'console.db.ledger'
    if not db.is_file():
        db=scene/'authority.db'
    with sqlite3.connect(db.as_uri()+'?mode=ro',uri=True) as conn:
        events=[json.loads(body) for body, in conn.execute('SELECT body FROM audit ORDER BY seq')]
        commands={key:json.loads(body) for key,body in conn.execute('SELECT id,body FROM commands')}
    rows=[json.loads(line) for p in paths for line in p.open(encoding='utf-8') if line.strip()]
    tx={r['command']:r['mono_ns'] for r in reversed(sorted(rows,key=lambda e:e['mono_ns'])) if r['stage']=='ros_send'}
    if (scene/'authority.db').is_file():
        for out in json.loads((scene/'result.json').read_text())['outputs']:
            tx.setdefault(out['command'],out['output_ns'])
    received={}
    for r in sorted(rows,key=lambda e:e['mono_ns']):
        if r['stage']=='peer_accept':
            received.setdefault(r['command'],r['mono_ns'])
    if (scene/'authority.db').is_file():
        for out in json.loads((scene/'result.json').read_text())['outputs']:
            if out.get('receive_ns'):
                received.setdefault(out['command'],out['receive_ns'])
    commit={}
    for r in sorted(rows,key=lambda e:e['mono_ns']):
        if r['stage']=='commit':
            for key in r['commands']:
                commit.setdefault(key,r['mono_ns'])
    issued=sorted([(t,commands[key]) for key,t in tx.items() if key in commands],key=lambda x:x[0])
    g3=any(e['event']=='physical_wait_changed' for e in events)
    waits=[]
    cycles=[]
    for i,e in enumerate(events):
        kind=e['event']
        if kind=='traffic_cycle':
            members=set(e['members'])
            edges={}
            for prior in events[:i]:
                if prior.get('robot') not in members:
                    continue
                if prior['event']==('physical_wait_changed' if g3 else 'grant_wait'):
                    if prior.get('blockers'):
                        edges[prior['robot']]=prior
                    else:
                        edges.pop(prior['robot'],None)
                elif prior['event']=='grant_committed':
                    edges.pop(prior['robot'],None)
            closure=max((x['mono_ns'] for x in edges.values()),default=None) if members<=edges.keys() else None
            outputs=[(t,c) for t,c in issued if t>=e['mono_ns'] and c.get('recovery')==e['incident']]
            incident=dict(id=e['incident'],members=sorted(members),appeared_ns=closure,
                          detected_ns=e['mono_ns'],kind='closed_wait_cycle',origin=cycle_origin,
                          injected={'injected':True,'natural':False,'unknown':None}[cycle_origin],
                          recovered=any(x['event']=='traffic_recovery_clear' and x.get('incident')==e['incident']
                                        and x.get('remaining')==0 for x in events))
            cycles.append(incident)
        elif kind==('physical_wait_changed' if g3 else 'grant_wait') and e.get('blockers'):
            # The G2 fallback is the recorded denial and may include queue arbitration.
            next_change=next((x['mono_ns'] for x in events[i+1:] if x.get('robot')==e['robot'] and
                              x['event']==kind and x.get('blockers')),float('inf'))
            outputs=[(t,c) for t,c in issued if e['mono_ns']<=t<next_change and c['robot']==e['robot'] and
                     c['job']==e.get('task_id') and c['op'] in ('stop','segment','handling','hold_position')]
            incident=dict(id=f"wait-{i}",robot=e['robot'],job=e.get('task_id'),blockers=e['blockers'],
                          appeared_ns=e.get('appeared_ns') or None,detected_ns=e['mono_ns'],
                          kind='physical_wait' if g3 else 'recorded_denial')
            waits.append(incident)
        else:
            continue
        if outputs:
            t,c=outputs[0]
            key=c['command_id']
            incident.update(command=key,output_ns=t,operation=c['op'],commit_ns=commit.get(key),
                            inbox_ns=received.get(key))
    def summarize(entries):
        pairs={'detect_to_output':('detected_ns','output_ns'),'appearance_to_detect':('appeared_ns','detected_ns'),
               'appearance_to_output':('appeared_ns','output_ns'),'detect_to_commit':('detected_ns','commit_ns'),
               'output_to_inbox':('output_ns','inbox_ns')}
        return dict(episodes=len(entries),without_new_output=sum('command' not in x for x in entries),
                    distributions_ms={k:dist([(x[b]-x[a])/1e6 for x in entries if x.get(a) and x.get(b)],100.)
                                      for k,(a,b) in pairs.items()},events=entries)
    return dict(waits=summarize(waits),cycles=summarize(cycles))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('scene',type=Path)
    parser.add_argument('output',type=Path)
    parser.add_argument('traces',type=Path,nargs='+')
    parser.add_argument('--cycle-origin',choices=('injected','natural','unknown'),default='unknown')
    args=parser.parse_args()
    args.output.write_text(json.dumps(report(args.scene.resolve(),args.traces,args.cycle_origin),indent=2),encoding='utf-8')

