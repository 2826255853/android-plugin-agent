"""Verify candidate import, update, recovery and grants on an Android emulator."""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import runpy
import sqlite3
import subprocess
from contextlib import closing
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from execution_isolation import SandboxConfig
from plugin_delivery import artifact_record
from plugin_generation import GenerationPipeline
from task_runtime import TaskStore, digest, encoded


SCRIPTS = Path(__file__).resolve().parent
D5 = runpy.run_path(str(SCRIPTS / "verify-stage-d5.py"))
D4 = D5["D4"]
APP = D4["APP"]
PROJECT = "D6 acceptance project"
NOTE = "Fictional note entered before update"
DB = "no_backup/desktop-candidates.db"
CDP = """
const [port, expression] = process.argv.slice(1);
const reply = await fetch(`http://127.0.0.1:${port}/json/list`);
const page = (await reply.json()).find(item => item.type === 'page' && item.url.startsWith('https://p-'));
if (!page) throw new Error('Plugin WebView missing');
const session = new WebSocket(page.webSocketDebuggerUrl);
const deadline = setTimeout(() => { session.close(); process.exitCode = 1; }, 8000);
session.addEventListener('open', () => session.send(JSON.stringify({
  id: 1, method: 'Runtime.evaluate',
  params: {expression, awaitPromise: true, returnByValue: true},
})));
session.addEventListener('message', event => {
  const message = JSON.parse(event.data);
  if (message.id !== 1) return;
  clearTimeout(deadline);
  session.close();
  if (message.error || message.result.exceptionDetails) throw new Error(JSON.stringify(message));
  console.log(JSON.stringify(message.result.result.value));
});
"""


def build(store, project_id, version, *, incompatible=False):
    spec = copy.deepcopy(D4["D2"]["SPEC"])
    spec.update(projectId=project_id, status="confirmed", version=version, title=f"D6 Notes {version}")
    if incompatible:
        spec["collections"][0]["fields"][0]["maxLength"] = 8
    task = store.bind_confirmed_spec(spec, confirmation_event_id=str(uuid4()),
                                     expected_sha256=digest(encoded(spec)), max_cost_micros=100_000)
    config = SandboxConfig(Path("qemu.exe"), Path("image"), "0" * 64, "0" * 64)
    with patch("plugin_generation.run_isolated", side_effect=D4["D2"]["pass_isolation"]):
        report = GenerationPipeline(store, config).run(task["taskId"])
    assert report["ok"], report
    record = artifact_record(store, report["artifact"]["sha256"])
    return record, store.export_build(task["taskId"]).read_bytes()


def check_files(phone, receipt, raw, directory=""):
    root = f"files/plugins/{receipt['pluginId']}/{directory}"
    with ZipFile(BytesIO(raw)) as archive:
        for name in archive.namelist():
            assert phone.adb("exec-out", "run-as", APP, "cat", root + name) == archive.read(name), name


def check_notes(phone, receipt, *, add=False):
    phone.launch()
    phone.tap("打开会话菜单")
    phone.tap("我的插件")
    phone.expect(receipt["pluginId"])
    phone.tap("打开")
    phone.expect("授权读取", "授权写入")
    pid = phone.shell("pidof", APP).strip()
    port = phone.adb("forward", "tcp:0", f"localabstract:webview_devtools_remote_{pid}").decode().strip()
    try:
        def evaluate(expression):
            result = subprocess.run(
                ["node", "--input-type=module", "-e", CDP, port, expression],
                capture_output=True, encoding="utf-8", timeout=15,
            )
            if result.returncode == 0:
                return json.loads(result.stdout)
            if "Plugin WebView missing" not in result.stderr:
                raise AssertionError(result.stderr)
            return None

        D4["wait_for"](lambda: evaluate(
            "document.querySelector('#status')?.textContent.includes('PERMISSION_DENIED')"),
            "read denied by default")
        assert evaluate("document.title") == receipt["pluginName"]
        assert evaluate("""call('data.write', {collection:'notes', record:{title:'Fictional denied write'}})
            .then(reply => reply.error.code)""") == "PERMISSION_DENIED"
        phone.tap("授权读取")
        if add:
            assert evaluate("""call('data.write', {collection:'notes', record:{title:'Fictional denied write'}})
                .then(reply => reply.error.code)""") == "PERMISSION_DENIED"
            phone.tap("授权写入")
            assert evaluate(f"call('data.write', {{collection:'notes', record:{{title:{json.dumps(NOTE)}}}}})"
                            ".then(reply => reply.ok)") is True
        assert evaluate("loadNotes()") is True
        assert evaluate("document.querySelector('#notes').innerText") == NOTE
    finally:
        phone.adb("forward", "--remove", f"tcp:{port}")
    phone.tap("返回插件列表")


def simulate_result_gap(phone, home, row):
    # Reproduce the durable state after the importer commits and before SQLite records the result.
    phone.shell("am", "force-stop", APP)
    working = home / "recovered-state.db"
    working.write_bytes(phone.adb("exec-out", "run-as", APP, "cat", DB))
    with closing(sqlite3.connect(working)) as db, db:
        db.execute("DELETE FROM candidate_events WHERE candidate_key=? AND action='commit_import'", (row[0],))
        db.execute("UPDATE candidates SET state='verified', byte_offset=?, capabilities=? WHERE key=?",
                   (json.loads(row[1])["sizeBytes"], '["data.read","data.write"]', row[0]))
    remote = "/data/local/tmp/stage-d6-candidates.db"
    phone.adb("push", str(working), remote)
    try:
        phone.shell("run-as", APP, "cp", remote, DB)
    finally:
        phone.shell("rm", remote)


def acceptance(phone, home):
    store = TaskStore(home / "tasks")
    phone.launch()
    phone.set_developer_mode(True, previous=False)
    phone.launch()
    phone.set_developer_mode(True, previous=True)
    codes = []
    with D4["Console"](home, "127.0.0.1", task_store=store.root) as receiver:
        port = receiver.address[1]
        route = f"tcp:{port}"
        address = f"https://127.0.0.1:{port}"
        phone.adb("reverse", "--no-rebind", route, route)
        try:
            D4["A5"]["pair"](phone, receiver, codes, address=address)
            device, = receiver.command("devices")
            phone.open_project("新建项目")
            phone.fill("项目名称", PROJECT)
            phone.tap("创建")
            phone.expect("候选包")
            (project_id,), = D4["rows"](phone, "desktop-conversations", "SELECT id FROM projects")

            def open_candidates():
                phone.tap("候选包")
                phone.expect("项目候选包")

            def review(record, raw):
                receipt = D4["D3"]["publish"](receiver, record, device)
                phone.tap(D4["REFRESH"])
                D4["wait_candidate"](phone, receipt, "offered")
                phone.tap("下载")
                D4["wait_candidate"](phone, receipt, "transferred", len(raw))
                phone.tap(D5["VERIFY"])
                row = D4["wait_candidate"](phone, receipt, "verified", len(raw))
                phone.expect(D5["REVIEW"], "导入")
                assert D4["staged"](phone, row) == raw
                return receipt, row

            open_candidates()
            record, first_zip = build(store, project_id, 1)
            first, row = review(record, first_zip)
            D5["assert_no_installation"](phone)
            button = next(node for node in phone.expect("导入") if node.get("text") == "导入")
            x1, y1, x2, y2 = map(int, re.findall(r"\d+", button.get("bounds")))
            tap = f"input tap {(x1 + x2) // 2} {(y1 + y2) // 2}"
            phone.shell(f"{tap}; {tap}")
            D4["wait_candidate"](phone, first, "imported")
            D5["event"](phone, row, "commit_import")
            D4["wait_for"](lambda: D4["absent"](phone, row), "cleanup after import")
            phone.tap("查看安装结果")
            phone.expect("安装成功", f"交付 ID {first['deliveryId']}", f"包 SHA-256 {first['packageSha256']}")
            phone.tap("返回候选包")
            check_files(phone, first, first_zip)
            phone.tap("返回会话")
            check_notes(phone, first, add=True)
            print("PASS initial import, duplicate confirmation, recorded result and separate grants", flush=True)

            phone.launch()
            phone.set_developer_mode(False, previous=True)
            phone.launch()
            phone.set_developer_mode(False, previous=False)
            phone.open_project(PROJECT)
            phone.tap("插件包")
            phone.expect("项目插件包", "查看安装结果")
            phone.tap("查看安装结果")
            nodes = phone.expect("安装成功", "返回列表", "可在「我的插件」中打开已安装的插件。")
            assert not any("SHA-256" in node.get("text", "") or "交付 ID" in node.get("text", "") for node in nodes)
            phone.launch(developer_mode=True)
            print("PASS developer mode defaults off, persists both ways and controls installed package details", flush=True)

            phone.open_project(PROJECT)
            open_candidates()
            record, update_zip = build(store, project_id, 2)
            update, row = review(record, update_zip)
            phone.tap("导入")
            D4["wait_candidate"](phone, update, "imported")
            D5["event"](phone, row, "commit_import")
            D4["wait_for"](lambda: D4["absent"](phone, row), "cleanup after update")
            check_files(phone, update, update_zip)
            check_files(phone, first, first_zip, ".previous/")
            receiver.command(f"delivery revoke {uuid4()} {update['deliveryId']}")
            simulate_result_gap(phone, home, row)
            phone.launch()
            phone.open_project(PROJECT)
            open_candidates()
            D4["wait_candidate"](phone, update, "imported")
            D5["event"](phone, row, "commit_import")
            check_files(phone, update, update_zip)
            print("PASS compatible update and committed-result recovery after revocation and restart", flush=True)

            record, invalid_zip = build(store, project_id, 3, incompatible=True)
            incompatible, row = review(record, invalid_zip)
            phone.tap("导入")
            D4["wait_candidate"](phone, incompatible, "rejected")
            phone.expect("安装失败", "新版本的数据模型不兼容，现有插件保持不变。")
            D5["event"](phone, row, "reject", "import_failed")
            assert D4["rows"](phone, "desktop-candidates", "SELECT import_error FROM candidates WHERE import_error IS NOT NULL") == [
                ("DATA_MODEL_INCOMPATIBLE",)]
            D4["wait_for"](lambda: D4["absent"](phone, row), "cleanup after rejection")
            check_files(phone, update, update_zip)
            check_files(phone, first, first_zip, ".previous/")
            phone.tap("返回会话")
            check_notes(phone, update)
            print("PASS incompatible update preserves active version, rollback files and existing note", flush=True)

            phone.shell("input", "keyevent", "KEYCODE_BACK")
            phone.open_project(PROJECT)
            open_candidates()
            withdrawn, row = review(record, invalid_zip)
            receiver.command(f"delivery revoke {uuid4()} {withdrawn['deliveryId']}")
            phone.tap("导入")
            D4["wait_candidate"](phone, withdrawn, "revoked")
            D5["event"](phone, row, "revoke")
            D4["wait_for"](lambda: D4["absent"](phone, row), "cleanup after revocation")
            check_files(phone, update, update_zip)
            print("PASS revoked candidate blocked at confirmation", flush=True)
            receiver.stop(*codes)
        finally:
            phone.adb("reverse", "--remove", route)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", default="emulator-5554")
    args = parser.parse_args()
    if not args.serial.startswith("emulator-"):
        parser.error("Stage D.6 acceptance uses an emulator")
    sdk = Path(os.environ.get("ANDROID_HOME") or Path(os.environ["LOCALAPPDATA"]) / "Android" / "Sdk")
    phone = D4["AcceptancePhone"](sdk / "platform-tools/adb.exe", args.serial)
    assert phone.shell("getprop", "sys.boot_completed").strip() == "1", "Start and unlock the emulator first"
    assert not phone.shell("pm", "list", "packages", APP).strip(), "Acceptance app is already installed"
    gradle = SCRIPTS.parent / "android-app"
    subprocess.run([str(gradle / "gradlew.bat"), ":app:assembleDebug", "-PstageA5Acceptance=true"], cwd=gradle, check=True)
    phone.adb("install", str(gradle / "app/build/outputs/apk/debug/app-debug.apk"))
    try:
        with TemporaryDirectory(prefix="stage-d6-android-") as temporary:
            acceptance(phone, Path(temporary))
    finally:
        phone.adb("uninstall", APP)


if __name__ == "__main__":
    main()
