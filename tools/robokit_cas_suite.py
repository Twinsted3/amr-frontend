"""Sequential Edge/CAS checks in separate loopback deployments. Keep the first failure, run independent cases."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
CASES = {
    'zero': ('commission', []),
    'business': ('commission', ['--business']),
    'finish': ('commission', ['--finish-cycle']),
    'profiles': ('operator', ['--profiles']),
    'registry': ('operator', []),
    'actions': ('operator', ['--actions']),
    'holding': ('operator', ['--holding']),
}
COMPLETE = {
    'catalog': ('catalog', []),
    'vehicles': ('vehicles', []),
    'records': ('records', []),
    'maplog': ('maplog', []),
    'safety': ('safety', []),
    'editor': ('editor', []),
    'orders': ('orders', []),
}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('folder', type=Path)
    p.add_argument('--reference', type=Path, help='可选的本地只读 SMAP，须有 LM1、LM2 和待核工艺点')
    subset = p.add_mutually_exclusive_group()
    subset.add_argument('--cases', nargs='+', choices=[*CASES, *COMPLETE])
    subset.add_argument('--complete', action='store_true', help='连同原地图库、工位、异常、订单和扩展按钮逐组运行')
    args = p.parse_args()
    folder = args.folder.resolve()
    folder.mkdir(parents=True)
    known = {**CASES, **COMPLETE}
    tests = {k: known[k] for k in (args.cases or (known if args.complete else CASES))}
    if args.reference:
        tests['reference'] = ('reference', [str(args.reference.resolve(strict=True))])
    result = {
        'revision': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        'changes': subprocess.check_output(
            ['git', 'status', '--porcelain', '-uall'], cwd=ROOT, text=True
        ).splitlines(),
        'cases': {},
    }
    for case, (name, extra) in tests.items():
        cmd = [sys.executable, '-B', '-u', f'tools/robokit_{name}_browser.py', str(folder / case), *extra]
        start = time.monotonic()
        with (folder / (case + '.log')).open('xb') as log:
            status = subprocess.run(cmd, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, check=False)
        row = dict(
            exit_code=status.returncode,
            seconds=round(time.monotonic() - start, 3),
            tool=cmd[3],
            options=extra,
        )
        result['cases'][case] = row
        (folder / 'summary.json').write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding='utf8'
        )
        print(case, row, flush=True)
    result['end_revision'] = subprocess.check_output(
        ['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True
    ).strip()
    result['end_changes'] = subprocess.check_output(
        ['git', 'status', '--porcelain', '-uall'], cwd=ROOT, text=True
    ).splitlines()
    result['clean_version'] = (
        result['revision'] == result['end_revision'] and not result['changes'] and not result['end_changes']
    )
    (folder / 'summary.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf8')
    return int(
        result['revision'] != result['end_revision']
        or any(item['exit_code'] for item in result['cases'].values())
    )


if __name__ == '__main__':
    sys.exit(main())
