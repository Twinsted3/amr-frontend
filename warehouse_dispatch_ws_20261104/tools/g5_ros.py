"""Linux, ROS 2 domain 91, virtual executors only. Kill only subprocesses started here."""
import json
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen, Request

from g5_scene import scene
from warehouse_sim.candidate_ros import isolated_domain


def main(out):
    isolated_domain()
    out.mkdir()
    profile = scene(out/'scene')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        port = sock.getsockname()[1]
    base = f'http://127.0.0.1:{port}/api/field/fleet'
    procs = {}
    def launch(n):
        cmd = (['console/app.py','--mode','field','--candidate-fleet',profile,'--db',out/'virtual.db','--port',str(port)]
               if n=='server' else ['-m','warehouse_sim.virtual_peer',profile,n,out/(n+'.db')])
        with (out/(n+'.log')).open('ab') as log:
            procs[n]=subprocess.Popen([sys.executable,'-u',*cmd],stdout=log,stderr=log)
    def kill(n):
        p = procs.pop(n)
        p.kill()
        p.wait(timeout=8)
    def get():
        return json.load(urlopen(base,timeout=2))
    def post(**data):
        return json.load(urlopen(Request(base+'/tasks',data=json.dumps(data).encode(),
                                         headers={'Content-Type':'application/json'}),timeout=5))
    def inbox():
        with sqlite3.connect((out/'v_1.db').resolve().as_uri()+'?mode=ro',uri=True) as db:
            return json.loads(db.execute("SELECT body FROM metadata WHERE key='model'").fetchone()[0])
    def wait(condition,timeout=22):
        start=time.monotonic()
        while time.monotonic()-start<timeout:
            if any(p.poll() is not None for p in procs.values()):
                raise RuntimeError('child process exited')
            try:
                value=condition()
                if value:
                    return value
            except (URLError,TimeoutError,ConnectionError):
                pass
            time.sleep(.04)
        raise TimeoutError('missing evidence')
    rows = []
    def save():
        (out/'restart.json').write_text(json.dumps(rows,indent=2))
    def ready():
        s=get()
        return len(s['vehicles'])==4 and not s['fenced'] and all(v['feedback_ready'] for v in s['vehicles'].values())
    try:
        for n in ['v_1','v_2','v_3','v_4','server']:
            launch(n)
        wait(ready)
        for job,selector in [('order',dict(pickup='PICK',dropoff='DROP')),('charge',dict(goal='CP_A'))]:
            post(type='transport' if job=='order' else 'charge',robot='v_1',id=job,**selector)
            if job=='order':
                post(operation='confirm_stock',id=job,station='PICK')
            end=time.monotonic()+140
            while time.monotonic()<end:
                s=get()
                if s['jobs'][job]['state']=='DONE':
                    break
                v=s['vehicles']['v_1']
                g=v['grant']
                if not g or (not g.get('workcell') and not g.get('charge_step')):
                    time.sleep(.04)
                    continue
                command=g['command_id']
                wait(lambda:(inbox()['active'] or {}).get('command_id')==command,4)
                procs['server'].send_signal(signal.SIGSTOP)
                wait(lambda:inbox()['retired'],4)
                done=inbox()
                assert done['active']['command_id']==command
                kill('server')
                kill('v_1')
                since=time.monotonic()
                launch('v_1')
                launch('server')
                def verified():
                    current=get()
                    a=current['vehicles']['v_1']
                    return current if (not current['fenced'] and a['boot']>v['boot'] and
                                       a['settled']==g['grant_id']) else None
                new=wait(verified)
                with sqlite3.connect(out/'v_1.db') as conn:
                    record=conn.execute('SELECT state FROM inbox WHERE id=?',(command,)).fetchall()
                    assert record==[('SUCCEEDED',)]
                row=dict(job=job,op=g['op'],step=g.get('charge_step') or g.get('workcell_phase'),
                         id=command,grant=g['grant_id'],boot=v['boot'],after=new['vehicles']['v_1']['boot'],
                         cargo=new['cargo'],soc=done['soc'],device=done.get('device'),handling=done.get('handling_result'),
                         starts=done['starts'],recovery_s=time.monotonic()-since,receipt=record)
                rows.append(row)
                print(row['op'],row['step'],row['recovery_s'],flush=True)
                save()
            else:
                raise TimeoutError(str(get()['vehicles']['v_1'].get('reason')))
        final=get()
        assert final['cargo']=={'order':'DROP'} and not final['workstations'] and not final['chargers']
        assert {'ingress','handling','egress','dock','start','supply','stop','unlock','depart'} <= {r['step'] for r in rows}
        assert 'workcell_action' in {r['op'] for r in rows}
        assert len(set(r['id'] for r in rows))==len(rows)
        print('PASS',len(rows))
    finally:
        for name in list(procs):
            kill(name)


if __name__=='__main__':
    main(Path(sys.argv[1]).resolve())
