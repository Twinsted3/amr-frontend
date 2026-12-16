"""Crash real SQLite-backed virtual processes; no external database arguments."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

from candidate_fleet_probe import prepare
from g5_backup import copy_checked
from warehouse_sim.fleet_execution import FleetExecution
from warehouse_sim.virtual_peer import VirtualPeer


CASES = ('before_commit','prepared','published','accepted','executed','received','backup','withdrawal','handoff','map')


def child(root,case):
    profile = prepare(root/'config')
    now = 100.
    service = FleetExecution(profile,root/'db',lambda:now)
    peers = {n:VirtualPeer(n,profile,root/n,lambda:now) for n in service.homes}

    def die():
        os._exit(79)

    def tick():
        nonlocal now
        now += .25
        for name,p in peers.items():
            p.advance()
            msg = p.query(service.query(name))
            if case in ('executed','received') and msg['phase']=='cleared':
                if case=='executed':
                    die()
                # Already received and verified, crash inside the SQL transaction.
                service.core.journal.db.set_trace_callback(lambda sql:die() if sql.startswith('UPDATE commands SET status=') else None)
            for env in service.observe(name,msg):
                if case=='prepared':
                    die()
                service.core.published(env['command'])
                if case=='published':
                    die()
                if case=='accepted':
                    p.store.accept(env['command'])
                    die()
                p.accept(json.loads(json.dumps(env)))
    tick()
    if case=='map':
        doc=json.loads((profile.parent/'candidate.smap').read_text())
        doc['header']['version']='2'
        proof=dict(operator='lab',reason='interruption',evidence='clean sessions',expected=1,version=2)
        service.request(dict(operation='map_save',document=doc,**proof))
        service.request(dict(operation='map_apply',**proof))
        tick()
        n='v_1'
        service.observe(n,peers[n].query(service.query(n)))
        die()
    if case=='handoff':
        service.request(dict(type='transport',id='j',robot='v_1',pickup='DROP_0',dropoff='DROP_3'))
        service.request(dict(operation='confirm_stock',id='j',station='DROP_0'))
        for _ in range(50):
            tick()
            if service.fleet.jobs['j'].loaded:
                break
        service.request(dict(operation='pause',id='j'))
        tick()
        service.request(dict(operation='handoff',id='j',robot='v_1',bay='DROP_2',clearance='HOME_2',
                             operator='lab',reason='test',evidence='verified stop'))
        for _ in range(80):
            tick()
            if service.core.traffic['cargo']['j']=='DROP_2':
                die()
        raise ValueError('no handoff')
    if case=='before_commit':
        service.core.journal.db.set_trace_callback(lambda sql:die() if sql=='COMMIT' else None)
    service.request(dict(id='j',type='move',robot='v_1',goal='DROP_0'))
    if case=='withdrawal':
        tick()
        service.request(dict(id='q',type='move',robot='v_1',goal='DROP_1'))
        for _ in range(5):
            tick()
            if service.fleet.jobs['q'].promise.get('state')=='accepted':
                service.request(dict(operation='cancel',id='q'))
                tick()
                if not peers['v_1'].state.get('orders'):
                    die()
        raise ValueError('ticket not withdrawn')
    tick()
    if case=='backup':
        copy_checked(root/'db',root/'clean')
        now+=1.4
        peers['v_1'].advance()
        die()
    for _ in range(20):
        tick()
    raise ValueError('fault not reached')


def verify(root,case):
    profile = root/'config/profile.json'
    now=110.
    storage=root/'db'
    damaged=None
    if case=='backup':
        # Only a throwaway copy under this newly created temporary directory is damaged.
        copy_checked(root/'clean',root/'broken')
        with (root/'broken').open('r+b') as f:
            f.write(b'broken header!!!')
        try:
            copy_checked(root/'broken',root/'invalid')
            raise AssertionError('bad backup accepted')
        except sqlite3.DatabaseError as exc:
            damaged=str(exc)
        storage=root/'restored'
        copy_checked(root/'clean',storage)
    s=FleetExecution(profile,storage,lambda:now)
    peers={n:VirtualPeer(n,profile,root/n,lambda:now) for n in s.homes}
    try:
        assert s.core.fenced
        before=peers['v_1'].state['starts']
        phase=s.core.traffic.get('map_tx',{}).get('phase')
        start=time.monotonic_ns()
        elapsed=None
        for i in range(90 if case=='handoff' else 5):
            now+=.25
            for n,p in peers.items():
                p.advance()
                for env in s.observe(n,p.query(s.query(n))):
                    if case!='handoff':
                        raise AssertionError('unexpected automatic replay')
                    p.accept(json.loads(json.dumps(env)))
            if elapsed is None and not s.core.fenced:
                elapsed=(time.monotonic_ns()-start)/1e6
        if case in ('prepared','published','accepted'):
            assert s.core.fenced and s.vehicles['v_1']['grant'] and before==0
        elif case=='before_commit':
            assert not s.fleet.jobs and not s.core.fenced
        elif case=='map':
            assert phase=='rollback' and not s.core.fenced and all(p.version==1 for p in peers.values())
        elif case=='withdrawal':
            assert s.fleet.jobs['q'].state=='CANCELLED' and not peers['v_1'].state['orders']
        elif case=='handoff':
            assert s.fleet.jobs['j'].state=='DONE' and s.core.traffic['cargo']=={'j':'DROP_3'}
        else:
            assert s.fleet.jobs['j'].state=='DONE' and peers['v_1'].state['starts']==before==1
        return dict(case=case,exit=79,fenced=s.core.fenced,initial_starts=before,corrupt_rejected=damaged,
                    reconcile_ms=elapsed,grants=s.snapshot()['health']['grants'],map_phase_on_open=phase,
                    final_starts=peers['v_1'].state['starts'],cargo=s.core.traffic['cargo'],
                    commands=[dict(id=x['id'],status=x['status']) for x in s.core.journal.commands()],
                    jobs={k:j.state for k,j in s.fleet.jobs.items()})
    finally:
        for p in peers.values():
            p.close()
        s.close()


if __name__=='__main__':
    cli=argparse.ArgumentParser()
    cli.add_argument('out',type=Path)
    cli.add_argument('--child',choices=CASES)
    args=cli.parse_args()
    if args.child:
        child(args.out,args.child)
    else:
        report=[]
        for case in CASES:
            with tempfile.TemporaryDirectory(prefix='g5-fault-') as name:
                result=subprocess.run([sys.executable,__file__,name,'--child',case],timeout=45)
                assert result.returncode==79,case
                report.append(verify(Path(name),case))
                print(case,'verified',flush=True)
                args.out.write_text(json.dumps(report,indent=2))
