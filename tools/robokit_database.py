"""Inspect a RoboKit SQLite ledger or take an online snapshot to a new path."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3


def inspect(db):
    owner = db.execute('PRAGMA application_id').fetchone()[0]
    if owner not in (0x414D520D, 0x414D520E) or db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise ValueError('运行库类型不符或完整性检查失败')
    state = json.loads(db.execute('SELECT body FROM state WHERE id=1').fetchone()[0])
    jobs = dict(db.execute('SELECT state,count(*) FROM rk_jobs GROUP BY state'))
    return dict(
        profile='field' if owner == 0x414D520E else 'loopback',
        warehouse=state['rk_profile'][0],
        vehicles=len(state['rk_profile'][1]),
        jobs=jobs,
        map_id=state.get('map_id'),
        pending_map=state.get('rk_pending'),
        scan=state.get('rk_scan', {}),
        events=db.execute('SELECT count(*) FROM rk_events').fetchone()[0],
    )


def snapshot(source, destination=None):
    source = Path(source).resolve(strict=True)
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as db:
        result = inspect(db)
        if destination:
            target = Path(destination).resolve()
            if any(Path(str(target) + s).exists() for s in ('', '-wal', '-shm', '-journal', '.site-lock')):
                raise FileExistsError(target)
            target.touch(exist_ok=False)
            with closing(sqlite3.connect(target)) as backup:
                db.backup(backup)
                result = inspect(backup)
        return result


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('source')
    p.add_argument('--copy-to')
    args = p.parse_args()
    print(json.dumps(snapshot(args.source, args.copy_to), ensure_ascii=False))
