import json,time,sys
from pathlib import Path
from urllib.request import urlopen, Request
from urllib.error import URLError
dest=Path(sys.argv[1])
count=int(sys.argv[2])
until=time.monotonic()+120
while time.monotonic()<until:
    try:
        data=json.load(urlopen('http://127.0.0.1:8866/api/state',timeout=2))
        s=data['state']
        if len(s.get('robots',{}))==count and s['durability']['adapters_ready'] and all(r['feedback_fresh'] and not r['blocked'] and not r['job'] for r in s['robots'].values()): break
    except (KeyError,URLError,TimeoutError): pass
    time.sleep(.5)
else: raise RuntimeError('Gazebo roster not ready')
doc=json.load(open(sys.argv[3]))
doc['header']['mapName']='G5-physical-'+str(count)
request=Request('http://127.0.0.1:8866/api/map-application',data=json.dumps(dict(document=doc,expected_map='warehouse')).encode(),headers={'Content-Type':'application/json'})
with urlopen(request,timeout=30) as response: ack=json.load(response)
time.sleep(1)
data=json.load(urlopen('http://127.0.0.1:8866/api/state',timeout=3))
dest.write_text(json.dumps(dict(ack=ack,robots=data['state']['robots'],events=data['events']),ensure_ascii=False))
assert ack['event']=='request_accepted' and any(e['event']=='map_applied' for e in data['events'])
