"""Exercise an isolated, unbound field console from a browser."""
import argparse
import json
from pathlib import Path
import re

from playwright.sync_api import expect, sync_playwright


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--base", required=True, help="URL of an isolated field console")
parser.add_argument("--out", type=Path, required=True)
parser.add_argument("--browser-channel", default="msedge")
args = parser.parse_args()
args.out.mkdir(parents=True, exist_ok=True)
base = args.base.rstrip("/")
fixture = {
    "header": {"mapName": "Field package smoke", "version": "1.0.6"},
    "advancedPointList": [{"instanceName": "LM1", "pos": {"x": 1, "y": 2}}],
}

with sync_playwright() as runner:
    with runner.chromium.launch(channel=args.browser_channel) as browser:
        page = browser.new_page(viewport={"width": 1536, "height": 1000})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        # This smoke test exercises no live vehicle command routes.
        page.route("**/api/vehicles/*/debug-control", lambda route: route.abort())
        assert page.request.get(base + "/api/health").json()["mode"] == "field"
        page.goto(base + "/vehicles")
        page.locator("#managed-vehicle-add").click()
        dialog = page.locator("#managed-vehicle-dialog")
        dialog.locator("[name=name]").fill("离线演示车")
        dialog.locator("[name=vehicle_type]").select_option("叉车式")
        dialog.locator("[name=brand]").select_option("诺达佳")
        dialog.locator("[name=host]").fill("192.0.2.12")
        dialog.locator("[name=port]").fill("19012")
        dialog.get_by_role("button", name="确定").click()
        page.get_by_role("link", name="调试 离线演示车").click()
        page.get_by_role("tab", name="车辆位置调整").click()
        expect(page.locator("#debug-position-map-empty")).to_have_text(re.compile("地图数据不可用"))
        expect(page.get_by_role("button", name="前进", exact=True)).to_be_disabled()
        page.goto(base + "/maps")
        page.locator("#map-import-open").click()
        dialog = page.locator("#map-import-dialog")
        dialog.locator("#map-file").set_input_files(
            {"name": "package-smoke.smap", "mimeType": "application/json", "buffer": json.dumps(fixture).encode()}
        )
        dialog.get_by_role("button", name="导入地图", exact=True).click()
        row = page.get_by_role("row").filter(has_text="Field package smoke")
        expect(row.get_by_role("cell", name="V1", exact=True)).to_be_visible()
        with page.expect_download() as downloaded:
            row.get_by_text(re.compile("调度库 / 地图 #")).click()
        assert downloaded.value.suggested_filename.endswith(".smap")
        page.screenshot(path=args.out / "field-package-maps.png")
        page.goto(base + "/tasks")
        page.locator("#cas-task-new").click()
        expect(page.locator("#cas-task-form-dialog")).to_be_visible()
        page.screenshot(path=args.out / "field-package-tasks.png")
        assert not errors, errors
        print("Field package browser smoke: PASS")
