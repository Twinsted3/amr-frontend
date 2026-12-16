"""Compare identical candidate callbacks on one host. Use the checkout on PYTHONPATH."""
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

from candidate_fleet_probe import prepare
from warehouse_sim.fleet_execution import FleetExecution
from warehouse_sim.virtual_peer import VirtualPeer


def run(root):
    path=prepare(root/'scene',4)
    s=FleetExecution(path,root/'ledger')
    peers={n:VirtualPeer(n,path,root/n) for n in s.homes}
    rows=[]
    original=s.core.journal.commit
    def measure(*args,**kwargs):
        start=time.perf_counter_ns()
        result=original(*args,**kwargs)
        rows[-1]['commit_us']=(time.perf_counter_ns()-start)/1000
        return result
    s.core.journal.commit=measure
    try:
        for i in range(65):
            for n,p in peers.items():
                sample=p.query(s.query(n))
                rows.append({'cycle':i,'peer':n})
                start=time.perf_counter_ns()
                assert not s.observe(n,sample)
                rows[-1]['callback_us']=(time.perf_counter_ns()-start)/1000
                rows[-1]['bytes']=s.core.journal.db.execute('SELECT length(cast(body as blob)) FROM state').fetchone()[0]
        def metrics(key):
            values=sorted(r[key] for r in rows[20:])
            return dict(mean=statistics.mean(values),p95=values[227],max=values[-1])
        return dict(source=str(sys.modules['warehouse_sim.fleet_execution'].__file__),
                    summary={k:metrics(k) for k in ('commit_us','callback_us','bytes')},raw=rows)
    finally:
        for peer in peers.values():
            peer.close()
        s.close()


if __name__=='__main__':
    with tempfile.TemporaryDirectory() as td:
        output=run(Path(td))
    Path(sys.argv[1]).write_text(json.dumps(output,indent=2))
    print(output['summary'])
