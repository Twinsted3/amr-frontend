"""Review a finished compressed fixed-arrival run on a stopped copy.
Use --expand once if the plain log copies are absent. The source archive and
controller/database evidence are preserved. A partial run never earns a pass.
"""
import argparse
from contextlib import ExitStack
import gzip
import json
import os
from pathlib import Path
import struct
import sys

from robokit_shift_audit import census


def read(file):
    return json.loads(file.read_text(encoding="utf-8-sig"))


def check_file(out, meta, compare, number=None):
    store = Path(str(out) + ".gz")
    if store.is_symlink() or out.is_symlink() or not store.is_file():
        raise ValueError("invalid log location")
    assert store.stat().st_size == meta["compressed"] > 0
    assert meta["records"] > 0 and (
        meta["bytes"] == 8 + 24 * meta["records"] if number else meta["bytes"] > 0
    )
    received = lines = 0
    last = None
    partial = out.with_name(out.name + ".expanding")
    with ExitStack() as stack:
        data = stack.enter_context(gzip.open(store, "rb"))
        if compare:
            assert out.is_file() and out.stat().st_size == meta["bytes"]
            target = stack.enter_context(out.open("rb"))
        else:
            if out.exists():
                raise FileExistsError(out)
            target = stack.enter_context(partial.open("xb"))
        while True:
            block = data.read(1024 * 1024)
            if not block:
                break
            if number and not received:
                assert block[:8] == struct.pack("<4sI", b"RKT1", number), store
            received += len(block)
            if received > meta["bytes"]:
                raise ValueError(f"large log: {out.name}")
            if not number:
                lines += block.count(b"\n")
                last = block[-1:]
            if compare:
                assert target.read(len(block)) == block, ("byte mismatch", out)
            elif target.write(block) != len(block):
                raise OSError("short output write")
        assert received == meta["bytes"] and (number or (lines == meta["records"] and last == b"\n")), out
        if compare:
            assert not target.read(1)
        else:
            target.flush()
            os.fsync(target.fileno())
    if not compare:
        # The temporary and final names are on the same volume. An existing final
        # name is never replaced even if a second reviewer was started concurrently.
        os.link(partial, out)
        partial.unlink()


def check_processes(cap, count):
    """A missing status or JSON false is not a successful PID exit."""
    size = (count + 19) // 20
    exits, pids = cap["controller_exits"], cap["recorder_pids"]
    if not isinstance(exits, list) or not isinstance(pids, list) or len(pids) != size or len(exits) != size:
        raise ValueError("incomplete controller process list")
    if not all(type(code) is int and code == 0 for code in [cap["server_exit"], *exits]):
        raise ValueError("missing or unsuccessful process exit")
    group = [cap["server_pid"], *pids]
    if not all(type(pid) is int and pid > 0 for pid in group) or len(set(group)) != len(group):
        raise ValueError("missing or repeated process identifier")


def validate(root, expand):
    if sys.flags.optimize:
        raise RuntimeError("Keep assertions enabled.")
    root = root.resolve()
    assert not (root / "failure.json").exists()
    assert (root / "tracks").is_dir() and not (root / "tracks").is_symlink()
    cap = read(root / "capture.json")
    options = read(root / "options.json")
    n = options["count"]
    assert type(n) is int and 4 <= n <= 100 and n % 4 == 0 and n == cap["vehicles"]
    assert cap["status"] == "CAPTURED_PENDING_OFFLINE_REVIEW"
    assert options["archive_traces"] is True and options["compact_tracks"] is True
    check_processes(cap, n)
    assert cap["order_census"] == read(root / "census.json") == census(root)
    assert cap["window"] == read(root / "window.json")
    assert cap["window"]["drained_ns"] >= cap["window"]["closed_ns"] >= cap["window"]["cutoff_ns"]
    assert type(cap["mirror"]) is bool and cap["mirror"] is options["mirror_traces"]
    items = []
    for offset in range(0, n, 20):
        pid = int((root / f"controller-{offset // 20}.ready").read_text(encoding="ascii"))
        assert pid == cap["recorder_pids"][offset // 20]
        m = read(root / f"archive-{offset}.json")
        count = min(20, n - offset)
        assert m["count"] == count and m["first"] == offset + 1 and m["mirror"] is cap["mirror"]
        names = {f"tracks/V{i}.bin": i for i in range(offset + 1, offset + count + 1)}
        names[f"motion-{offset}.jsonl"] = None
        assert set(names) == set(m["streams"])
        for relative, number in names.items():
            out = root / relative
            items.append((out, m["streams"][relative], number))
    assert sum(x[1]["bytes"] for x in items) == cap["logs_raw"]
    assert sum(x[1]["compressed"] for x in items) == cap["logs_stored"]
    expected = {Path(str(x[0]) + ".gz") for x in items}
    assert expected == set(root.glob("motion-*.jsonl.gz")) | set((root / "tracks").glob("*.bin.gz"))
    for out, meta, number in items:
        compare = bool(out.exists())
        if cap["mirror"] or not expand:
            assert compare, ("missing paired recording or use --expand", out)
        check_file(out, meta, compare, number)
    assert {x[0] for x in items} == set(root.glob("motion-*.jsonl")) | set((root / "tracks").glob("*.bin"))


def review(folder, expand=False):
    from robokit_trial_audit import audit

    if not read(folder / "options.json").get("archive_traces"):
        raise ValueError("expected --archive-traces")
    result = json.loads(json.dumps(audit(folder, expand=expand), ensure_ascii=False))
    existing = folder / "independent.json"
    if existing.exists():
        if read(existing) != result:
            raise ValueError("existing independent review does not match the complete record")
    else:
        with existing.open("x", encoding="utf8") as f:
            json.dump(result, f, indent=2, ensure_ascii=False)
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("folder", type=Path)
    p.add_argument("--expand", action="store_true", help="同目录只新建缺失的普通日志，已有文件逐字节比较")
    args = p.parse_args()
    answer = review(args.folder.resolve(), args.expand)
    print("Archive, grants, TCP acceptance, job feedback and positions agree.")
    print("Business order to first output (ms):", answer["business_ms"]["output"])
    print("Other measurements and any threshold breaches:", args.folder / "independent.json")
