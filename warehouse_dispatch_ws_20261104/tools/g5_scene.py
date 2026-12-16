"""Disposable four-session cutover lab built from the G4 fixture."""
import copy
import json
from pathlib import Path


def scene(root):
    root = Path(root)
    root.mkdir()
    folder = Path(__file__).parent/'resources'
    cfg = json.loads((folder/'workcell.json').read_text())
    doc = json.loads((folder/cfg['smap']).read_text())
    for i,x in enumerate((-3,17),3):
        lane = [f'PARK_{i}', f'RESERVE_{i}', f'CP_PARK_{i}', f'PP_PARK_{i}']
        cfg['vehicles'][f'v_{i}']=lane[0]
        cfg['charge_exits'][lane[2]]=lane[3]
        cfg['stops'].extend(lane)
        for j,name in enumerate(lane):
            pos=dict(x=x+6*j,y=26)
            doc['advancedPointList'].append(dict(instanceName=name,className='LocationMark',pos=pos,dir=0))
            if j:
                doc['advancedCurveList'].append(dict(instanceName=lane[j-1]+'-'+name,
                    startPos=dict(instanceName=lane[j-1],pos=dict(x=pos['x']-6,y=26)),
                    endPos=dict(instanceName=name,pos=pos),controlPos1=dict(x=pos['x']-4,y=26),
                    controlPos2=dict(x=pos['x']-2,y=26),clearance_width_m=5,
                    drive_reverse=False,className='BezierPath'))
    (root/cfg['smap']).write_text(json.dumps(doc))
    path = root/'profile.json'
    path.write_text(json.dumps(cfg))
    (root/'v2.json').write_text(json.dumps(revised(doc),indent=2))
    return path


def revised(original):
    doc = copy.deepcopy(original)
    doc['header']['version']='2'
    for point in doc['advancedPointList']:
        cell = point.get('workcell')
        if cell:
            cell['map_version']='2'
            if cell['kind']=='pickup':
                cell['pickup_height_m']=.265
    # Replace one directed approach by a verifiable two-edge path on the same centreline.
    edge = next(e for e in doc['advancedCurveList'] if e['instanceName']=='H2-WAIT')
    a,b = edge['startPos'],edge['endPos']
    mid = dict(instanceName='NEW_LINK',pos=dict(x=8,y=8))
    doc['advancedPointList'].append(dict(mid,className='LocationMark',dir=0))
    doc['advancedCurveList'].remove(edge)
    for p,q in ((a,mid),(mid,b)):
        def at(k):
            return {axis:(p['pos'][axis]*(3-k)+q['pos'][axis]*k)/3 for axis in ('x','y')}
        doc['advancedCurveList'].append(dict(edge,instanceName=p['instanceName']+'-'+q['instanceName'],
            startPos=p,endPos=q,controlPos1=at(1),controlPos2=at(2)))
    return dict(document=doc,version=2,chargers={'CP_A':dict(charge_rate=.00008)})


if __name__=='__main__':
    import sys
    print(scene(Path(sys.argv[1])))
