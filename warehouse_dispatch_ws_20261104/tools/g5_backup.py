"""Copy a candidate authority database to a NEW file. Opening it still requires vehicle reconciliation."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3


def copy_checked(source, destination):
    source = Path(source).resolve(strict=True)
    target = Path(destination).resolve()
    if any(Path(str(target)+suffix).exists() for suffix in ('','-wal','-shm','-journal','.lock')):
        raise FileExistsError(target)
    with closing(sqlite3.connect(source.as_uri()+'?mode=ro',uri=True)) as src:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:
            raise ValueError('damaged journal')
        target.touch(exist_ok=False)
        with closing(sqlite3.connect(target)) as dest:
            dest.execute('PRAGMA synchronous=FULL')
            src.backup(dest)
            if dest.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:
                raise ValueError('invalid backup')
            revision, body = dest.execute('SELECT revision,body FROM state WHERE id=1').fetchone()
            state = json.loads(body)
            vehicles = state['traffic']['vehicles']
            if not vehicles or not state['traffic'].get('configuration'):
                raise ValueError('not a candidate ledger')
            return dict(revision=revision,vehicles=len(vehicles),
                        outstanding=dest.execute("SELECT count(*) FROM commands WHERE status!='ACKNOWLEDGED'").fetchone()[0],
                        cargo=state['traffic']['cargo'],grants=[n for n,v in vehicles.items() if v['grant']])


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('source',type=Path)
    cli.add_argument('destination',type=Path)
    args=cli.parse_args()
    print(json.dumps(copy_checked(args.source,args.destination)))
