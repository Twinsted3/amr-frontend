"""One continuous stock CAS scenario. Connect only to the expected loopback fixture PID."""
import argparse
import json
from pathlib import Path
import sys

if sys.flags.optimize:
    raise SystemExit("Assertions required")
from playwright.sync_api import sync_playwright, expect
from robokit_orders_browser import FleetPage
from robokit_local import demo_map
from robokit_joint_browser import BrowserSession, acquire, exercise_fleet, stop_chain
from robokit_trial import wait


def save(path, obj):
    with path.open("x", encoding="utf8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)


class Scene(BrowserSession):
    def __init__(self, args):
        self.expected_pid = args.server_pid
        super().__init__(args.folder, args.port, args.server_pid, 'line-resume' if args.resume else 'line')

    def task(self, key, state, check=lambda j: True):
        def step():
            job = next((j for j in self.state()["tasks"] if j["id"] == key), None)
            if job and job["state"] in ("failed", "cancelled", "rejected") and job["state"] != state:
                raise AssertionError((key, job["state"], job.get("detail"), job.get("vehicle")))
            if job and job["state"] == state and check(job):
                return job

        return wait(step, 110)

    def snapshot(self, tag):
        state = self.state()
        save(self.folder / (tag + ".json"), state)
        print(tag, [(j["id"], j["state"]) for j in state["tasks"]], flush=True)
        return state


def workshop(source):
    if source.suffix.lower() != ".smap" or source.stat().st_size > 2**20:
        raise ValueError("需要本次启动器生成的 demo.smap")
    doc = json.loads(source.read_text(encoding="utf-8-sig"))
    if doc != demo_map():
        raise ValueError("示例图与启动器不一致")
    return doc


def commission(t, app, demo_smap=None):
    page = app.page
    # Acquire all vehicles explicitly at their regular CAS debug entries.
    for v in ("V2", "V3", "V4", "V1"):
        acquire(page, t, v)

    def hit(op):
        page.locator('[data-rk="' + op + '"]:visible').first.click()

    hit("scan")
    expect(page.locator("#mapping-readiness")).to_contain_text("扫图中")
    expect(page.locator("#rk-image-time")).to_contain_text("模拟扫描")
    assert page.locator("#rk-image").evaluate("im=>im.naturalWidth") == 560
    app.capture("scanning")
    hit("finish")
    expect(page.locator("#mapping-readiness")).to_contain_text("等待获取")
    hit("result")
    expect(page.locator("#rk-result")).to_contain_text("草稿")
    choices = [m for m in t.api("state")["maps"] if m.get("scan_draft")]
    assert len(choices) == 1, choices
    draft = choices[0]["id"]
    raw = t.api(f"maps/{draft}/edit")["map"]
    save(t.folder / "scan-document.json", raw)
    assert raw.get("normalPosList") and not raw.get("advancedPointList")
    if demo_smap:
        # Exercise the manual route with the launcher's own file, byte for byte.
        # The scan stays in the library as a separate, unedited draft.
        source = demo_smap
        doc = workshop(source)
    else:
        site = demo_map()
        doc = dict(
            raw,
            header=dict(raw.get("header", {}), mapName="one_line"),
            advancedPointList=site["advancedPointList"],
            advancedCurveList=site["advancedCurveList"],
        )
        source = t.folder / "one_line.smap"
        save(source, doc)
    name = doc["header"]["mapName"]
    page.goto(t.url + "/maps")
    page.locator("#map-import-open").click()
    page.locator("#map-file").set_input_files(source)
    page.locator("#map-import button[type=submit]").click()
    row = page.locator("#map-list tbody tr").filter(has_text=name)
    expect(row).to_have_count(1)
    t.mid = int(row.locator("button[data-map]").first.get_attribute("data-map"))
    assert t.mid != draft
    edited = t.api(f"maps/{t.mid}/edit")["map"]
    assert edited == doc
    assert t.api(f"maps/{draft}/edit")["map"] == raw
    save(t.folder / "saved-document.json", edited)
    row.locator(".map-button-primary").click()
    expect(page.locator("#map-stations")).to_contain_text("A2")
    page.goto(t.url + "/maps")
    row.locator("[data-field-map-apply]").click()
    wait(lambda: t.state().get("active_map_id") == t.mid, 45)
    expect(page.locator("#field-active-map")).to_contain_text(name)
    app.capture("fleet-map")
    for n in (1, 2, 3, 4):
        v = f"V{n}"
        page.goto(t.url + "/vehicles")
        page.get_by_role("link", name="调试 " + v, exact=True).click()
        expect(page.locator("#debug-vehicle-title")).to_contain_text(v)
        page.locator("#rk-location").select_option("A" + str(n))
        hit("locate")
        wait(lambda: t.state()["vehicles"][v].get("station") == "A" + str(n))
        expect(page.locator("#debug-control-status")).to_contain_text("已定位")
    wait(lambda: t.api("health")["eligible"] == 4, 30)
    t.snapshot("commissioned")
    app.open()
    app.create("outbound", "move", "V1", "B1")
    app.settled("outbound")
    app.create("return", "move", "V1", "A1")
    app.settled("return")
    app.capture("navigation")
    assert t.state()["vehicles"]["V1"]["station"] == "A1"


def cycle_and_restock(t, app):
    # P has pallet 1001 and X has 1002 after the two complementary transfers.
    # Run P->D twice. A real urgent V2 move must return 1001 before round two.
    app.open()
    app.enter("restock", "transport", "V2", "P")
    app.select("pick", "D")
    app.select("exit", "B2")
    app.select("priority", "100")
    app.item("recfile").fill("shelf/standard.shelf")
    page = app.page.context.new_page()
    page.set_default_timeout(14000)
    page.on("pageerror", lambda e: app.errors.append(str(e)))
    page.on("response", app.read)
    page.on("dialog", lambda d: d.accept("2") if d.type == "prompt" else d.accept())
    try:
        page.goto(t.url + "/tasks")
        page.locator("#cas-task-new").click()
        page.locator("#cas-task-path-form[aria-busy=false]").wait_for()
        page.locator("[name=taskType]").select_option("transport")
        page.locator("[name=pathName]").fill("stock-cycle")
        for k, v in (
            ("startStation", "P"),
            ("startOperation", "pickup"),
            ("endStation", "D"),
            ("endOperation", "dropoff"),
            ("endPoint", "B1"),
        ):
            page.locator("[name=" + k + "]").select_option(v)
        for k, v in (("startHeight", "0.28"), ("endHeight", "0.10"), ("runHeight", "0.24")):
            page.locator("[name=" + k + "]").fill(v)
        page.locator(".cas-task-switch").click()
        page.locator("#cas-task-save").click()
        row = page.locator("tbody tr").filter(has_text="stock-cycle")
        row.locator("[data-cas-action=execute]").click()

        def first_leg():
            return next(
                (
                    j
                    for j in t.state()["tasks"]
                    if j["spec"].get("work", {}).get("repeats") == 2
                    and j["state"] == "executing"
                    and j.get("grant")
                ),
                None,
            )

        first = wait(first_leg, 15)
        assert first["vehicle"] == "V1" and not first.get("rounds_done")
        app.click("submit")
        waiting = t.task("restock", "queued")
        assert waiting["priority"] == 100 and not waiting.get("output_ns") and not waiting.get("grant")
        app.capture("restock-queued")
        t.snapshot("cycle-and-refill")
        refill = app.settled("restock")
        assert refill["vehicle"] == "V2" and refill["custody"]["cleared"] == "B2"
        resumed = t.task(first["id"], "executing", lambda j: j.get("rounds_done") == 1)
        assert resumed["grant"] != first["grant"]
        t.snapshot("second-round")
        page.screenshot(path=t.folder / "second-round.png", full_page=True, animations="disabled")
        cycle = app.settled(first["id"])
        expect(row).to_contain_text("已完成", timeout=16000)
        assert cycle["rounds_done"] == 2 and cycle["custody"]["holder"] == "D"
        assert cycle["custody"]["cleared"] == "B1"
        assert len({s["grant"] for s in cycle["wire_sends"]}) == 2
        app.trace(first["id"])
        assert "轮次" in app.item("trace").text_content()
        t.snapshot("cycle-complete")
    finally:
        page.close()
    app.open()
    app.enter("ordinary", "transport", "V1", "Q")
    app.select("pick", "D")
    app.select("exit", "B1")
    app.item("recfile").fill("shelf/standard.shelf")
    app.click("submit")
    normal = app.settled("ordinary")
    assert normal["custody"]["holder"] == "Q" and normal["custody"]["cleared"] == "B1"
    app.capture("ordinary")


def check_in(t, app):
    page = app.page.context.new_page()
    page.set_default_timeout(25000)
    page.on("pageerror", lambda e: app.errors.append(str(e)))
    page.on("response", app.read)
    page.on("dialog", lambda d: d.accept("本机虚拟工位已核实") if d.type == "prompt" else d.accept())
    try:
        page.goto(t.url + "/tasks")
        for kind in ("inspection", "maintenance"):
            name = "line-" + kind
            page.locator("#cas-task-new").click()
            page.locator("#cas-task-path-form[aria-busy=false]").wait_for()
            page.locator("[name=taskType]").select_option(kind)
            page.locator("[name=pathName]").fill(name)
            page.locator("[name=endStation]").select_option("A1")
            page.locator("[name=endPoint]").select_option("B1")
            page.locator("#cas-task-save").click()
            row = page.locator("tbody tr").filter(has_text=name)
            row.locator("[data-cas-action=execute]").click()
            expect(row).to_contain_text("待人工确认", timeout=30000)
            page.screenshot(path=t.folder / (name + ".png"), full_page=True, animations="disabled")
            t.snapshot(name + "-waiting")
            row.locator("[data-cas-action=receipt]").click()
            expect(row).to_contain_text("已完成", timeout=30000)
    finally:
        page.close()


def continuation(t, app):
    before = next(j for j in t.state()["tasks"] if j["kind"] == "chain")
    assert before["state"] == "unknown" and before["vehicle"] == "V1"
    for v in ("V2", "V3", "V4", "V1"):
        acquire(app.page, t, v)
    paused = t.task(before["id"], "paused")
    assert paused["grant"] == before["grant"] and paused["segments"] == before["segments"]
    t.snapshot("grant-checked")
    app.page.goto(t.url + "/tasks")
    app.page.locator("[data-cas-kind=chain]").click()
    row = app.page.locator("tbody tr").filter(has_text="preserve-grant")
    expect(row).to_contain_text("已暂停")
    row.locator("[data-cas-action=resume]").click()
    expect(row).to_contain_text("已完成", timeout=45000)
    after = t.task(before["id"], "succeeded")
    assert after["grant"] == before["grant"] and after["segments"] == before["segments"]
    assert after["command"] == before["command"] and len(after["wire_sends"]) == 1
    app.capture("resumed-chain")
    app.open()
    app.trace(after["id"])
    done = t.snapshot("final")
    assert len(done["tasks"]) == 13 and all(j["state"] == "succeeded" for j in done["tasks"])
    assert not done.get("hold") and not done.get("error") and not done.get("cycles")
    stations = {k: v["station"] for k, v in done["vehicles"].items()}
    assert stations == {"V1": "A1", "V2": "B2", "V3": "B3", "V4": "B4"}, stations
    assert abs(done["vehicles"]["V1"]["fork"]["fork_height"] - 0.18) < 0.005
    app.page.goto(t.url + "/")
    expect(app.page.locator("#map-canvas")).to_be_visible()
    app.page.wait_for_timeout(1000)
    app.capture("final-overview")


def main(a):
    if a.demo_smap:
        if a.resume:
            raise ValueError("恢复时使用原库地图，不能重新导入")
        workshop(a.demo_smap)
    t = Scene(a)
    with sync_playwright() as engine:
        browser = engine.chromium.launch(channel="msedge")
        context = browser.new_context(viewport={"width": 1536, "height": 980}, reduced_motion="reduce")
        page = context.new_page()
        app = FleetPage(t, page)
        try:
            if a.resume:
                continuation(t, app)
            else:
                commission(t, app, a.demo_smap)
                exercise_fleet(app)
                t.snapshot("four-complete")
                cycle_and_restock(t, app)
                check_in(t, app)
                stop_chain(page, t)
                paused = t.snapshot("before-restart")
                assert (
                    len(paused["tasks"]) == 13
                    and sum(j["state"] == "succeeded" for j in paused["tasks"]) == 12
                )
                assert next(j for j in paused["tasks"] if j["kind"] == "chain")["state"] == "paused"
            assert t.api("health")["pid"] == t.expected_pid
            assert not app.errors, app.errors
        except BaseException:
            app.capture("failure")
            print(page.locator("body").inner_text()[-850:], app.errors, flush=True)
            t.snapshot("failure")
            raise
        finally:
            save(t.folder / "browser.json", dict(errors=app.errors, posts=app.evidence))
            browser.close()
    print("EDGE COMPLETED", a.resume, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("folder", type=Path)
    p.add_argument("--server-pid", type=int, required=True)
    p.add_argument("--port", type=int, default=18936)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--demo-smap", type=Path, help="首次联验直接导入本轮启动器生成的 demo.smap")
    main(p.parse_args())
