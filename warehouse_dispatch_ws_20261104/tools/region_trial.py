"""Isolated closure and demand tests using Fleet, actual return orders and traffic grants."""
import argparse
import json
from pathlib import Path
import tempfile

from warehouse_sim.route_graph import RouteGraph
from warehouse_sim.fleet_core import Fleet
from warehouse_sim.durable_dispatch import DurableDispatch
from warehouse_sim.traffic_policy import TrafficStops
from warehouse_sim.lightweight_execution import LightweightExecution
from warehouse_sim.admission_policy import parking_for_idle_workstations


def scenario(enabled, closed=False):
    xy = {'ORIGIN':(10,10),'PP_WEST':(4,10),'PP_EAST':(20,10),'PICK':(28,10),
          'WEST':(10,25),'CP_WEST':(4,25),'CP_EAST':(28,22)}
    points = {n:dict(instanceName=n,pos=dict(x=x,y=y)) for n,(x,y) in xy.items()}
    edges = []
    for i,j in [('PP_WEST','ORIGIN'),('ORIGIN','PP_EAST'),('PP_EAST','PICK'),('PICK','CP_EAST'),
                ('ORIGIN','WEST'),('WEST','CP_WEST')]:
        for a,b in ((i,j),(j,i)):
            edges.append(dict(startPos=points[a],endPos=points[b],controlPos1=points[a]['pos'],controlPos2=points[b]['pos']))
    graph = RouteGraph(document=dict(advancedPointList=list(points.values()),advancedCurveList=edges),clearance=lambda x,y:True)
    pos = {'first':'ORIGIN','reserve':'WEST'}
    f = Fleet(graph,pos,feedback_handling=True)
    f.regional_parking = enabled
    f.configure_workload_charging(dict(station_groups={n:'east' if xy[n][0]>=20 else 'west' for n in xy}))
    f.predictive_charging = False
    with tempfile.TemporaryDirectory() as tmp:
        svc = DurableDispatch(f,Path(tmp)/'journal','zones')
        e = LightweightExecution(svc,pos,TrafficStops.load(graph.stations))
        for n,s in pos.items():
            f.update(n,s,.84,0)
        # Two known pending releases. Hold business admission during the staging interval.
        svc.request(dict(type='transport',id='first',pickup='PICK',dropoff='ORIGIN'),0)
        if closed:
            e.closed_edges.add(('ORIGIN','PP_EAST'))
        plan = parking_for_idle_workstations(f,pos,{'first':'PP_WEST','reserve':'PP_EAST'},
                                             set(),now=0,closed=e.closed_edges)
        f.jobs['first'].state='PAUSED'
        svc.queue_returns(plan,0,clearance=True)
        for _ in range(5):
            e.step()
        parked = e.positions['first']
        result = dict(regional=enabled,closed=closed,decision=plan,positions=dict(e.positions),
                      empty_return_m=graph.distance('ORIGIN',parked),to_next_m=graph.distance(parked,'PICK'),
                      physical_overlap=e.overlap_cells,events=f.events)
        if not closed:
            f.jobs['first'].state='QUEUED'
            for _ in range(30):
                e.step()
                if f.jobs['first'].state=='DONE':
                    break
            result.update(finish_tick=e.tick,job=f.jobs['first'].state,physical_overlap=e.overlap_cells)
        svc.close()
        return result


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('output',type=Path)
    rows=[scenario(False),scenario(True),scenario(True,True)]
    parser.parse_args().output.write_text(json.dumps(rows,indent=2,ensure_ascii=False))
    assert all(not r['physical_overlap'] for r in rows)
    assert [r['positions']['first'] for r in rows]==['PP_WEST','PP_EAST','PP_WEST']
    assert all(r['job']=='DONE' for r in rows[:2])
