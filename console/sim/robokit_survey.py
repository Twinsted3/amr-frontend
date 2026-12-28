"""Explicitly synthetic 2D workshop scan for the independent TCP rehearsal."""


def survey_scan():
    # The test controller uses a separate coordinate frame. Corners correspond to
    # (-90,-60), (220,-60), (-90,30), (220,30) m in the route frame.
    pts = [{'x': i, 'y': y} for i in range(-100, 211) for y in (-55, 35)]
    pts += [{'x': x, 'y': i} for i in range(-54, 35) for x in (-100, 210)]
    return dict(header=dict(mapName='coil_scan_lab', version='1.0.6', resolution=0.05),
                normalPosList=pts, simulation=True)


def survey_anchors():
    return [dict(scan=dict(x=x, y=y), route=dict(x=x+10, y=y-5))
            for x in (-100, 210) for y in (-55, 35)]
