"""Exercise candidate package checks and review in an isolated emulator app."""

from __future__ import annotations

import argparse
import json
import os
import runpy
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree


SCRIPTS = Path(__file__).resolve().parent
D4 = runpy.run_path(str(SCRIPTS / "verify-stage-d4.py"))
A5 = D4["A5"]
APP = D4["APP"]
Console = D4["Console"]
PROJECT = "D5 acceptance project"
VERIFY = "校验并审阅"
REVIEW = "审阅候选包"

REPLY_FIXTURES = r"""
import json
import sys
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

directory, fixture_path, *args = sys.argv[1:]
sys.path.insert(0, directory)
sys.argv[1:] = args
import desktop_receiver as receiver
from task_runtime import encoded

fixture = Path(fixture_path)
real_query, real_read = receiver.list_candidates, receiver.read_candidate

def fixtures():
    if not fixture.exists():
        return {}
    return json.loads(fixture.read_text(encoding="ascii"))

def variant(receipt, mode):
    if mode is None:
        return receipt, None
    if mode == "identity":
        return {**receipt, "pluginName": "Different Plugin"}, None
    if mode == "manifest":
        return {**receipt, "manifestSha256": "0" * 64}, None
    if mode == "range":
        return {**receipt, "hostApi": {"min": "1.0.0", "max": "1.1.0"}}, None
    raw = fixture.with_suffix(".zip").read_bytes()
    if mode == "tamper":
        return receipt, bytes([raw[0] ^ 1]) + raw[1:]
    if mode == "invalid":
        payload = bytes(len(raw))
        return {**receipt, "packageSha256": sha256(payload).hexdigest()}, payload
    assert mode == "api"
    stream = BytesIO()
    manifest_hash = None
    with ZipFile(BytesIO(raw)) as document, ZipFile(stream, "w") as staged:
        for entry in document.infolist():
            data = document.read(entry)
            if entry.filename == "manifest.json":
                manifest = json.loads(data)
                assert manifest["hostApi"] == {"min": "1.0.0", "max": "1.0.0"}
                manifest["hostApi"] = {"min": "2.0.0", "max": "2.0.0"}
                data = encoded(manifest) + b"\n"
                manifest_hash = sha256(data).hexdigest()
            staged.writestr(entry, data)
    payload = stream.getvalue()
    assert manifest_hash and len(raw) == len(payload)
    return {**receipt, "packageSha256": sha256(payload).hexdigest(),
            "manifestSha256": manifest_hash,
            "hostApi": {"min": "2.0.0", "max": "2.0.0"}}, payload

def query(store, request, scope, *, clock):
    page = real_query(store, request, scope, clock=clock)
    modes = fixtures()
    page["receipts"] = [variant(receipt, modes.get(receipt["deliveryId"]))[0] for receipt in page["receipts"]]
    return page

def read(store, request, scope, *, clock):
    selected = request["deliveryId"]
    mode = fixtures().get(selected)
    if mode is None:
        return real_read(store, request, scope, clock=clock)
    original, _ = real_read(store, {"type": "delivery.lookup", "deliveryId": selected}, scope, clock=clock)
    receipt, payload = variant(original, mode)
    if request["type"] == "delivery.lookup":
        return receipt, None
    assert request["packageSha256"] == receipt["packageSha256"]
    _, segment = real_read(store, {**request, "packageSha256": original["packageSha256"]}, scope, clock=clock)
    start = request["offset"]
    return receipt, payload[start:start + len(segment)] if payload is not None else segment

receiver.list_candidates, receiver.read_candidate = query, read
sys.exit(receiver.main())
"""


def event(phone, row, action, reason=None):
    events = D4["rows"](phone, "desktop-candidates",
                        "SELECT candidate_key, action, reason FROM candidate_events")
    assert events.count((row[0], action, reason)) == 1, events


def assert_no_installation(phone):
    entries = phone.shell("run-as", APP, "ls", "-A", "files/plugins").strip()
    preferences = phone.shell("run-as", APP, "find", "shared_prefs", "-name", "installed_plugins.xml").strip()
    assert not entries
    if preferences:
        data = ElementTree.fromstring(phone.shell("run-as", APP, "cat", preferences))
        assert data.findtext("./string[@name='items']", default="[]") == "[]"


def acceptance(phone, home):
    store = D4["TaskStore"](home / "tasks")
    fixture = home / "fixture"
    codes = []
    phone.launch()
    with Console(home, "127.0.0.1", reply_fault=fixture, task_store=store.root) as receiver:
        port = receiver.address[1]
        route = f"tcp:{port}"
        address = f"https://127.0.0.1:{port}"
        phone.adb("reverse", "--no-rebind", route, route)
        try:
            A5["pair"](phone, receiver, codes, address=address)
            device, = receiver.command("devices")
            phone.open_project("新建项目")
            phone.fill("项目名称", PROJECT)
            phone.tap("创建")
            phone.expect("候选包")
            (project_id,), = D4["rows"](phone, "desktop-conversations", "SELECT id FROM projects")
            record, raw = D4["build"](store, project_id)
            fixture.with_suffix(".zip").write_bytes(raw)
            phone.tap("候选包")
            modes = {}

            def transfer(mode=None):
                receipt = D4["D3"]["publish"](receiver, record, device)
                if mode:
                    modes[receipt["deliveryId"]] = mode
                    updated = fixture.with_suffix(".json")
                    updated.write_text(json.dumps(modes), encoding="ascii")
                    updated.replace(fixture)
                phone.tap(D4["REFRESH"])
                D4["wait_candidate"](phone, receipt, "offered")
                phone.tap("下载")
                row = D4["wait_candidate"](phone, receipt, "transferred", len(raw))
                return receipt, row

            cases = [
                ("tamper", "package_hash_mismatch", "ZIP 大小或 SHA-256 与交付回执不一致。"),
                ("size", "package_hash_mismatch", "ZIP 大小或 SHA-256 与交付回执不一致。"),
                ("identity", "plugin_identity_mismatch", "插件清单摘要、身份、版本或 API 范围与交付回执不一致。"),
                ("manifest", "plugin_identity_mismatch", "插件清单摘要、身份、版本或 API 范围与交付回执不一致。"),
                ("range", "plugin_identity_mismatch", "插件清单摘要、身份、版本或 API 范围与交付回执不一致。"),
                ("api", "incompatible_host_api", "插件要求的宿主 API 版本不兼容（当前 1.0.0）。"),
                ("invalid", "invalid_package", "ZIP 未通过宿主的插件包检查。"),
            ]
            for mode, reason, message in cases:
                receipt, row = transfer(None if mode == "size" else mode)
                if mode == "size":
                    phone.shell("run-as", APP, "truncate", "-s", str(len(raw) - 1), D4["staged_path"](row))
                phone.tap(VERIFY)
                D4["wait_candidate"](phone, receipt, "rejected")
                phone.expect("校验未通过", message)
                event(phone, row, "reject", reason)
                assert D4["absent"](phone, row)
                print(f"PASS {mode} rejected and private ZIP removed", flush=True)

            receipt, row = transfer()
            phone.tap(VERIFY)
            D4["wait_candidate"](phone, receipt, "verified", len(raw))
            label = f"{receipt['pluginName']} · {receipt['pluginVersion']}"
            phone.expect(REVIEW, f"项目 {PROJECT}", f"来源电脑 {address}", label,
                         "包大小与 SHA-256 校验通过", receipt["packageSha256"],
                         "读取插件数据 (data.read)", "写入插件数据 (data.write)")
            assert D4["staged"](phone, row) == raw
            event(phone, row, "verify")
            phone.tap("导入")
            phone.expect("候选包已校验，当前版本尚未接入候选包安装。")
            assert_no_installation(phone)
            phone.launch()
            phone.open_project(PROJECT)
            phone.tap(D4["CANDIDATE"])
            phone.expect("已校验，待确认")
            phone.tap(REVIEW)
            phone.expect("包大小与 SHA-256 校验通过", "写入插件数据 (data.write)")
            phone.tap("取消导入")
            D4["wait_candidate"](phone, receipt, "cancelled")
            phone.expect("已取消")
            event(phone, row, "cancel")
            assert D4["absent"](phone, row)
            assert_no_installation(phone)
            print("PASS review fields, import stays pending, restart, cancel and no installation", flush=True)
            receiver.stop(*codes)
        finally:
            phone.adb("reverse", "--remove", route)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", default="emulator-5554")
    args = parser.parse_args()
    if not args.serial.startswith("emulator-"):
        parser.error("Stage D.5 acceptance uses an emulator")
    sdk = Path(os.environ.get("ANDROID_HOME") or Path(os.environ["LOCALAPPDATA"]) / "Android" / "Sdk")
    phone = D4["AcceptancePhone"](sdk / "platform-tools/adb.exe", args.serial)
    assert phone.shell("getprop", "sys.boot_completed").strip() == "1", "Start and unlock the emulator first"
    assert not phone.shell("pm", "list", "packages", APP).strip(), "Acceptance app is already installed"
    gradle = SCRIPTS.parent / "android-app"
    subprocess.run([str(gradle / "gradlew.bat"), ":app:assembleDebug", "-PstageA5Acceptance=true"], cwd=gradle, check=True)
    phone.adb("install", str(gradle / "app/build/outputs/apk/debug/app-debug.apk"))
    try:
        with TemporaryDirectory(prefix="stage-d5-android-") as temporary, patch.dict(
                Console.__init__.__globals__, REPLY_FAULTS=REPLY_FIXTURES):
            acceptance(phone, Path(temporary))
    finally:
        phone.adb("uninstall", APP)


if __name__ == "__main__":
    main()
