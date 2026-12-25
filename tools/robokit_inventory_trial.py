"""Exercise pickup, dropoff and RFID uncertainty through the ordinary field server.

Each case uses a new loopback fleet and its own physical pallet inventory. The
stock launcher restores the same database and the same controller checkpoints.
Use --edge for the original CAS queue and trace, or --review FILE for offline
verification of completed fixtures. No site or controller address is accepted.
"""
import argparse
import base64
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import struct
import sys
import time

from robokit_local import Deployment, check_settings, create, demo_map, lock_site_database, read
from robokit_order_trial import Orders
from robokit_trial import wait

CASES = ("missing", "occupied", "wrong-tag")


class Client(Orders):
    """Exercise the HTTP surface only. Physical inventory is checked offline."""

    def __init__(self, demo):
        self.folder = demo.folder
        self.url = demo.url
        hello = self.api("health")
        state = self.state()
        assert hello["pid"] == demo.child.pid and hello["mode"] == "field" and hello["ready"]
        assert state["profile"] == "rk" and state["simulated"] is True and state["writable"]
        assert set(state["vehicles"]) == {"V1", "V2", "V3", "V4"}
        self.mid = state["active_map_id"]
        assert self.mid

    def submit_work(self, case):
        self.orders([dict(id="clear-lane", robot="V2", target="B2")])
        self.task("clear-lane", "succeeded")
        if case == "wrong-tag":
            self.orders(
                [
                    dict(
                        id="delivery",
                        type="transport",
                        robot="V1",
                        pickup="P",
                        target="D",
                        exit="B2",
                        handover=dict(station="X", exit="B1", robot="V2", rfid=999),
                    )
                ]
            )
            return "delivery"
        cycle = case == "missing"
        record = self.api(
            "task-management/path",
            dict(
                taskName="stock-" + case,
                taskType="transport",
                startPos=dict(station="P", operation="pickup", forkHeight=0.28),
                endPos=dict(station="D" if cycle else "Q", operation="dropoff", forkHeight=0.10),
                map_id=self.mid,
                waypoint=[],
                endPoint="B1",
                runHeight=0.24,
                isCycle=cycle,
                pry="medium",
                desc="",
            ),
        )
        self.api(
            "field/execute-record",
            dict(
                kind="path",
                id=record["id"],
                revision=record["revision"],
                map_id=self.mid,
                repeats=2 if cycle else 1,
            ),
        )
        return record["id"]

    def protected(self, key, case):
        def fault():
            s = self.state()
            j = next((x for x in s["tasks"] if x["id"] == key), None)
            if not j:
                return False
            if j["state"] in ("failed", "cancelled", "succeeded", "rejected"):
                raise AssertionError((case, j["state"], j.get("detail")))
            v = s["vehicles"]["V1"]
            return (
                j["state"] == "unknown"
                and j["leg"] == int(case == "occupied")
                and j.get("rounds_done", 0) == int(case == "missing")
                and v.get("stopped")
                and v.get("station") == ("Q" if case == "occupied" else "P")
                and (
                    j.get("custody", {}).get("state") == "mismatch"
                    if case == "wrong-tag"
                    else "中断" in j["detail"]
                )
            )

        wait(fault, 80)
        current = self.state()
        job = next(j for j in current["tasks"] if j["id"] == key)
        history = self.api("field/fleet/history?id=" + key)
        create(self.folder / "fault.json", current)
        create(self.folder / "trace.json", history)
        assert job["state"] == "unknown" and job["vehicle"] == "V1" and job["grant"]
        assert history["jobs"][0]["custody"] == job["custody"]
        check_custody(case, job, history["cargo"])
        return job

    def deny_unsafe(self, job):
        errors = {}
        for op, options in (
            ("resend", {}),
            ("redo", dict(new_id="must-not-run")),
            ("resume", {}),
            ("cancel", {}),
        ):
            try:
                self.action(job, op, **options)
            except ValueError as exc:
                assert exc.args[0] == 409, exc.args
                errors[op] = json.loads(exc.args[1])["error"]
            else:
                raise AssertionError(("unverified operation accepted", op))
        create(self.folder / "rejections.json", errors)


def check_custody(case, job, cargo):
    c = job["custody"]
    assert c["grant"] == job["grant"] and c["vehicle"] == job["vehicle"] == "V1"
    assert c["holder"] == ("V1" if case == "occupied" else None)
    if case == "missing":
        assert c["state"] == "pickup_pending" and c["station"] == "P" and c["round"] == 2
        assert [x["stage"] for x in cargo] == ["pickup", "dropoff", "exit"]
        assert all(x["round"] == 1 and x["grant"] != c["grant"] for x in cargo)
        assert [x["station"] for x in cargo] == ["P", "D", "B1"]
    elif case == "occupied":
        assert c["state"] == "dropoff_pending" and c["station"] == "Q" and c["mass"] == 250
        assert len(cargo) == 1 and cargo[0]["stage"] == "pickup" and cargo[0]["grant"] == c["grant"]
    else:
        assert c["state"] == "mismatch" and c["tag"] == 999 and c["observed"] == [1001]
        assert not cargo


def observe_ui(t, key, case):
    from playwright.sync_api import sync_playwright, expect
    from robokit_orders_browser import FleetPage

    with sync_playwright() as engine:
        browser = engine.chromium.launch(channel="msedge")
        page = browser.new_page(viewport={"width": 1536, "height": 960}, reduced_motion="reduce")
        app = FleetPage(t, page)
        try:
            app.open()
            row = app.row(key)
            expect(row).to_contain_text("待核对")
            expect(app.row("competing")).to_contain_text("排队中")
            text = row.inner_text()
            assert "已完成" not in text
            app.capture("protected")
            app.trace(key)
            # Trace is closed by FleetPage.trace(). The captured trace contents
            # and visible row must report the same evidence boundary.
            trace = app.item("trace").text_content()
            for view in (text, trace):
                assert "货物归属 P" not in view
                if case == "missing":
                    assert "第 2 轮" in view and "取货未确认" in view and "货物归属待核对" in view
                elif case == "occupied":
                    assert "卸货点 Q" in view and "上次确认在 V1" in view and "卸货未确认" in view
                else:
                    assert "RFID 不符" in view and "指定标签 999" in view and "实读 1001" in view
                    assert "货物归属待核对" in view
            if case != "wrong-tag":
                assert "轮次" in trace
            assert not app.errors and not app.evidence
            create(
                t.folder / "page.json",
                dict(
                    task=text,
                    queued=app.row("competing").inner_text(),
                    errors=app.errors,
                    writes=app.evidence,
                ),
            )
        finally:
            browser.close()


def run(root, case, base, port, edge):
    cfg = check_settings(
        dict(version=1, scenario="fleet", base=base, http=port, speed=10, exercise_faults=True)
    )
    root.mkdir(parents=True, exist_ok=False)
    create(root / "demo.json", cfg)
    create(root / "demo.smap", demo_map())
    create(root / "inventory.json", {"P": 1001, "Q": 1002})
    with lock_site_database(root / "demo"):
        for again in (False, True):
            demo = Deployment(root, cfg, again)
            try:
                with demo:
                    demo.start()
                    t = Client(demo)
                    if not again:
                        assert not t.state()["tasks"]
                        key = t.submit_work(case)
                        job = t.protected(key, case)
                        t.orders([dict(id="competing", robot="V2", target="A1", priority=100)])
                    else:
                        restored = t.state()
                        assert not any(v["owned"] for v in restored["vehicles"].values())
                        create(t.folder / "unowned.json", restored)
                        for vehicle in ("V1", "V2", "V3", "V4"):
                            t.command("acquire", vehicle)
                        wait(lambda: all(v["owned"] for v in t.state()["vehicles"].values()))
                        job = t.protected(key, case)
                        for k in (
                            "grant",
                            "vehicle",
                            "command",
                            "segments",
                            "map_id",
                            "wire_sends",
                            "id",
                            "leg",
                        ):
                            assert before[k] == job[k], k
                    t.deny_unsafe(job)
                    other = t.task("competing", "queued")
                    assert not any(other.get(k) for k in ("vehicle", "grant", "command", "output_ns"))
                    if edge:
                        observe_ui(t, key, case)
                    # Include more than one ordinary push and poll interval even without a browser.
                    time.sleep(1.1)
                    before = t.task(key, "unknown")
                    assert before["grant"] == job["grant"] and before["segments"] == job["segments"]
                    create(demo.folder / "end-state.json", t.state())
            finally:
                create(
                    demo.folder / "stopped.json",
                    dict(stamp_ns=time.time_ns(), exit_codes=[p.poll() for p in demo.children]),
                )
            assert all(p.returncode == 0 for p in demo.children)
            create(demo.folder / "v1-after-stop.json", read(root / "appliances" / "V1.json"))


def lines(file):
    with file.open(encoding="utf8") as stream:
        yield from map(json.loads, stream)


def review(root, case):
    frames, accepted, actions = {}, {}, Counter()
    results = {}
    first = root / "run-0001"
    second = root / "run-0002"
    expected_load = case != "missing"
    target = "Q" if case == "occupied" else "P"
    for folder in (first, second):
        assert read(folder / "stopped.json")["exit_codes"] == [0, 0]
        assert set(read(folder / "rejections.json")) == {"resend", "redo", "resume", "cancel"}
        state = read(folder / "end-state.json")
        assert not state["error"] and state["hold"]
        truck = state["vehicles"]["V1"]
        image = read(folder / "v1-after-stop.json")
        saved = image["state"]
        assert saved["station"] == truck["station"] == target
        assert not saved["queue"] and saved["load"] == expected_load
        assert saved["cargo"] == (1001 if expected_load else None)
        assert (
            saved["fork"]["fork_pressure_actual"]
            == truck["fork"]["fork_pressure_actual"]
            == (250 if expected_load else 0)
        )
        inv = image["inventory"]
        assert inv["contents"] == ({"Q": 1002} if expected_load else {"D": 1001, "Q": 1002})
        assert inv["revision"] == (1 if expected_load else 2)
        assert sorted(list(inv["contents"].values()) + ([saved["cargo"]] if expected_load else [])) == [
            1001,
            1002,
        ]
        (job,) = [j for j in state["tasks"] if j["kind"] == "transport"]
        assert len(state["tasks"]) == 3 and job["state"] == "unknown"
        assert job.get("rounds_done", 0) == int(case == "missing")
        assert len(job["wire_sends"]) == {"missing": 4, "occupied": 2, "wrong-tag": 1}[case]
        assert saved["history"][job["segments"][-1]["task_id"]] == (4 if case == "wrong-tag" else 5)
        blocked = next(j for j in state["tasks"] if j["id"] == "competing")
        assert blocked["state"] == "queued" and not blocked.get("grant") and not blocked.get("output_ns")
        trace = read(folder / "trace.json")
        check_custody(case, job, trace["cargo"])
        assert job["grant"] == trace["jobs"][0]["grant"]
        for event in lines(folder / "motion.jsonl"):
            actions[event["event"]] += 1
            if event["event"] in ("completed", "rack-empty", "rack-occupied"):
                ident = event["task_id"]
                assert ident and ident not in results
                results[ident] = (event["vehicle"], event["target"], event["status"])
        for record in lines(folder / "wire.jsonl"):
            if record["direction"] != "rx":
                continue
            packet = base64.b64decode(record["frame"], validate=True)
            magic, version, seq, size, op, reply, route, codec, tail = struct.unpack(
                ">BBHIHHHBB", packet[:16]
            )
            assert (magic, version, size) == (90, 2, len(packet) - 16)
            assert op not in (3002, 3051, 3067)
            if op != 3066:
                continue
            assert not any((reply, route, codec, tail)) and folder == first
            segments = json.loads(packet[16:])["move_task_list"]
            key = segments[0]["task_id"]
            assert key not in frames
            frames[key] = (record["vehicle"], seq, segments)
        for event in lines(folder / "accepted-0.jsonl"):
            key = event["ids"][0]
            assert folder == first and key not in accepted
            accepted[key] = event
    assert actions["loaded"] == 1 and actions["unloaded"] == int(not expected_load)
    assert actions["rack-empty"] == int(case == "missing") and actions["rack-occupied"] == int(
        case == "occupied"
    )
    assert actions["boot-restored"] == 4
    assert set(frames) == set(accepted)
    with closing(sqlite3.connect((root / "runtime.db").as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        assert db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        jobs = {k: json.loads(row) for k, row in db.execute("SELECT id,body FROM rk_jobs")}
        assert {j["id"]: j["state"] for j in jobs.values()} == {
            job["id"]: "unknown",
            "clear-lane": "succeeded",
            "competing": "queued",
        }
        rows = [json.loads(x[0]) for x in db.execute("SELECT evidence FROM rk_cargo ORDER BY rowid")]
        assert rows == trace["cargo"]
        check_custody(case, jobs[job["id"]], rows)
        used = set()
        segments = set()
        for key, g, leg, v, mid, body in db.execute(
            "SELECT job,grant_id,leg,vehicle,map_id,segments FROM rk_intents"
        ):
            group = json.loads(body)
            ids = [s["task_id"] for s in group]
            assert ids[0] not in used and not segments.intersection(ids)
            used.add(ids[0])
            segments.update(ids)
            assert key != "competing" and mid == jobs[key]["map_id"]
            (sent,) = [r for r in jobs[key]["wire_sends"] if r["task_id"] == ids[0]]
            assert (sent["grant"], sent["leg"], sent["vehicle"]) == (g, leg, v)
            assert frames[ids[0]] == (v, sent["sequence"], group)
            signed = accepted[ids[0]]
            assert (signed["vehicle"], signed["ids"]) == (v, ids)
            assert sent["commit_ns"] <= signed["accepted_ns"] <= sent["feedback_ns"]
            for s in group:
                assert results[s["task_id"]][:2] == (v, s["id"])
        assert used == set(accepted) and segments == set(results)
    return dict(
        case=case,
        station=target,
        physical_load=saved["cargo"],
        inventory=inv["contents"],
        holder=job["custody"]["holder"],
        custody_state=job["custody"]["state"],
        original=job["id"],
        grant=job["grant"],
        detail=job["detail"],
        rounds_done=job.get("rounds_done", 0),
        rejected_per_session=4,
        competing="queued",
        accepted=len(accepted),
        segments=len(results),
        failed_segments=sum(x[-1] == 5 for x in results.values()),
        receipts=len(rows),
        after_restart=0,
        edge=all((f / "page.json").is_file() for f in (first, second)),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    parser.add_argument("--base", type=int, default=39204)
    parser.add_argument("--http", type=int, default=18941)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--edge", action="store_true")
    mode.add_argument("--review", type=Path, help="new JSON output for read-only review")
    args = parser.parse_args()
    root = args.folder.resolve()
    if len(set(args.cases)) != len(args.cases):
        parser.error("duplicate case")
    if not args.review:
        if not 20000 <= args.base <= 65138 - 600 * (
            len(args.cases) - 1
        ) or not 1024 <= args.http <= 20000 - len(args.cases):
            parser.error("invalid loopback port range")
        root.mkdir(exist_ok=False, parents=True)
    checks = {}
    for i, key in enumerate(args.cases):
        target = root / key
        if not args.review:
            run(target, key, args.base + 600 * i, args.http + i, args.edge)
        checks[key] = review(target, key)
        if args.edge:
            assert checks[key]["edge"]
        print(key, checks[key]["detail"], checks[key]["inventory"], flush=True)
    create(args.review or root / "summary.json", checks)


if __name__ == "__main__":
    if sys.flags.optimize:
        raise SystemExit("Assertions required for the inventory trial")
    main()
