"""Small deterministic SMAP builder for isolated traffic and workcell experiments."""

from robokit_trial import wait


class Plan:
    def __init__(self, name):
        self.name = name
        self.points = {}
        self.edges = []

    def point(self, key, x, y, kind='LocationMark', pre=None, **properties):
        assert key not in self.points
        pt = dict(instanceName=key, pos=dict(x=x, y=y), dir=0.0, ignoreDir=True, className=kind, **properties)
        if pre is not None:
            pt['property'] = [dict(key='prepoint', type='string', stringValue=pre)]
        self.points[key] = pt
        return key

    def link(self, a, b, *, one_way=False, reverse=None):
        for start, end in [(a, b)] if one_way else [(a, b), (b, a)]:
            source, target = self.points[start], self.points[end]
            backwards = (
                (target['className'] == 'ActionPoint' or source['className'] == 'ChargePoint')
                if reverse is None
                else (reverse if start == a else not reverse)
            )
            self.edges.append(
                dict(
                    instanceName=start + '-' + end,
                    className='DegenerateBezier',
                    property=[
                        dict(
                            key='direction',
                            type='int',
                            int32Value=int(backwards),
                            value='MQ==' if backwards else 'MA==',
                        )
                    ],
                    startPos=dict(instanceName=start, pos=source['pos']),
                    endPos=dict(instanceName=end, pos=target['pos']),
                )
            )

    def chain(self, *points, one_way=False):
        for a, b in zip(points, points[1:]):
            self.link(a, b, one_way=one_way)

    def station(self, name, pre, x, y, kind='ActionPoint'):
        self.point(name, x, y, kind, pre)
        self.link(pre, name)

    def document(self):
        return dict(
            header=dict(mapName=self.name, version='1.0.6'),
            advancedPointList=list(self.points.values()),
            advancedCurveList=self.edges,
        )


def commission(t, doc, positions=None):
    for i in range(1, t.n + 1):
        t.command('acquire', f'V{i}')
    wait(lambda: all(s['owned'] for s in t.state()['vehicles'].values()))
    t.command('scan')
    t.command('finish')
    mid = t.command('result')['id']
    t.mid = t.api(f'maps/{mid}/edit', dict(map=doc, use=True))['id']
    t.api('field/map-application', dict(id=t.mid))
    for i in range(1, t.n + 1):
        key = f'V{i}'
        station = positions[key] if positions else f'A{i}'
        t.command('locate', key, map_id=t.mid, station=station)
    wait(lambda: t.api('health')['eligible'] == t.n)
    return t.mid
