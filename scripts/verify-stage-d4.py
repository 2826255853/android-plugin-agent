"""Verify the real project candidate UI and durable downloads on a booted Android emulator."""

from __future__ import annotations

import argparse
import json
import os
import runpy
import sqlite3
import subprocess
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from desktop_receiver import now
from execution_isolation import SandboxConfig
from plugin_delivery import artifact_record, publish_candidate
from plugin_generation import GenerationPipeline, generate_files
from task_runtime import FILE_BYTES, TaskStore, digest, encoded


SCRIPTS = Path(__file__).resolve().parent
D3 = runpy.run_path(str(SCRIPTS / "verify-stage-d3.py"))
D2 = D3["D2"]
A5 = runpy.run_path(str(SCRIPTS / "verify-stage-a5.py"))
register = runpy.run_path(str(SCRIPTS / "verify-dialogue-refresh.py"))["register"]
APP = A5["APP"]
Console = D3["A2"]["Console"]
wait_for = A5["wait_for"]
PROJECT_NAME = "D4 acceptance project"
CANDIDATE = "候选包 (1)"
CONTINUE = "继续下载"
COLLECTED = "已收齐，待校验"
REFRESH = "刷新候选包"
SEGMENT = 256 * 1024
PRIVATE = "no_backup/desktop-candidate-packages"

# This runs only in the acceptance receiver. Authentication and the bytes come from the real handler.
REPLY_FAULTS = r"""
import sys
import time
from pathlib import Path

directory, fault_path, *args = sys.argv[1:]
sys.path.insert(0, directory)
sys.argv[1:] = args
from desktop_receiver import ReceiverHandler, main

fault = Path(fault_path)
respond = ReceiverHandler.respond_body

def read_fault():
    try:
        return fault.read_text(encoding="ascii").split()
    except FileNotFoundError:
        return []

def respond_with_fault(self, status, body, content_type, headers=None):
    if status != 206:
        return respond(self, status, body, content_type, headers)
    delivery = headers["X-Delivery-Id"]
    offset = int(headers["Content-Range"].split()[1].split("-")[0])
    with fault.with_suffix(".ranges").open("a", encoding="ascii") as log:
        log.write(f"{delivery} {offset} {headers['X-Delivery-Request-Id']}\n")
    active = read_fault()
    mode, selected, start = active if active else ("", "", "0")
    if delivery != selected or offset != int(start):
        return respond(self, status, body, content_type, headers)
    if mode == "hold":
        while read_fault() == active:
            time.sleep(0.05)
        return
    assert mode == "truncate"
    self.close_connection = True
    self.send_response_only(status)
    self.send_header("Connection", "close")
    self.send_header("Content-Type", content_type)
    self.send_header("Content-Length", str(len(body)))
    for name, value in headers.items():
        self.send_header(name, value)
    self.end_headers()
    self.wfile.write(body[:len(body) // 2])

ReceiverHandler.respond_body = respond_with_fault
sys.exit(main())
"""


class AcceptancePhone(A5["Android"]):
    @staticmethod
    def has_label(node, label):
        if label in {REFRESH, "下载", CONTINUE, "取消下载"} and node.get("enabled") != "true":
            return False
        return A5["Android"].has_label(node, label)


def build(store, project_id):
    spec = {**D2["SPEC"], "projectId": project_id, "status": "confirmed"}
    task = store.bind_confirmed_spec(spec, confirmation_event_id=str(uuid4()),
                                     expected_sha256=digest(encoded(spec)), max_cost_micros=100_000)

    def padded_files(value):
        files = generate_files(value)
        # ZIP entries are stored. Ensure the real archive requires more than one maximum-sized segment.
        css = files["app.css"]
        files["app.css"] = css + b"\n/*" + b"x" * (FILE_BYTES - len(css) - 6) + b"*/\n"
        manifest = json.loads(files["manifest.json"])
        for resource in manifest["files"]:
            if resource["path"] == "app.css":
                resource["sha256"] = digest(files["app.css"])
        files["manifest.json"] = encoded(manifest) + b"\n"
        return files

    # This acceptance targets delivery. Reuse D.2's fixed isolation reports for the fixture.
    config = SandboxConfig(Path("qemu.exe"), Path("image"), "0" * 64, "0" * 64)
    with (patch("plugin_generation.generate_files", side_effect=padded_files),
          patch("plugin_generation.run_isolated", side_effect=D2["pass_isolation"])):
        report = GenerationPipeline(store, config).run(task["taskId"])
    assert report["ok"], report
    record = artifact_record(store, report["artifact"]["sha256"])
    raw = store.export_build(task["taskId"]).read_bytes()
    assert SEGMENT < len(raw) < 2 * SEGMENT and digest(raw) == record["packageSha256"]
    return record, raw


def rows(phone, database, query):
    data = phone.adb("exec-out", "run-as", APP, "cat", f"no_backup/{database}.db")
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(data)
        return db.execute(query).fetchall()


def candidate_rows(phone):
    return rows(phone, "desktop-candidates", "SELECT key, receipt, state, byte_offset, request_id FROM candidates")


def wait_candidate(phone, receipt, state, offset=0):
    def find():
        matching = [row for row in candidate_rows(phone) if json.loads(row[1])["deliveryId"] == receipt["deliveryId"]]
        assert len(matching) <= 1
        if matching and matching[0][2:4] == (state, offset):
            return matching[0]

    return wait_for(find, f"{state} at offset {offset}")


def staged_path(row):
    return f"{PRIVATE}/{row[0]}-{json.loads(row[1])['packageSha256']}.part"


def staged(phone, row):
    return phone.adb("exec-out", "run-as", APP, "cat", staged_path(row))


def absent(phone, row):
    return not phone.shell("run-as", APP, "find", PRIVATE, "-name", Path(staged_path(row)).name).strip()


def ranges(fault, receipt):
    path = fault.with_suffix(".ranges")
    if not path.is_file():
        return []
    return [(int(offset), request) for line in path.read_text(encoding="ascii").splitlines()
            for delivery, offset, request in [line.split()] if delivery == receipt["deliveryId"]]


def interrupt(phone, fault, receipt):
    fault.write_text(f"truncate {receipt['deliveryId']} {SEGMENT}", encoding="ascii")
    phone.tap(REFRESH)
    wait_candidate(phone, receipt, "offered")
    phone.tap("下载")
    row = wait_candidate(phone, receipt, "interrupted", SEGMENT)
    phone.expect(CONTINUE, "候选包传输中断，可续传。")
    return row


def acceptance(phone, home):
    store = TaskStore(home / "tasks")
    fault = home / "reply-fault"
    phone.launch(developer_mode=True)
    with Console(home, "127.0.0.1", reply_fault=fault, task_store=store.root) as receiver:
        port = receiver.address[1]
        route = f"tcp:{port}"
        phone.adb("reverse", "--no-rebind", route, route)
        try:
            register(phone, f"https://127.0.0.1:{port}", receiver.pin)
            device, = receiver.command("devices")
            device_id = device["deviceId"]
            phone.open_project("新建项目")
            phone.fill("项目名称", PROJECT_NAME)
            phone.tap("创建")
            phone.expect("候选包")
            (project_id,), = rows(phone, "desktop-conversations", "SELECT id FROM projects")
            record, raw = build(store, project_id)
            receipt = D3["publish"](receiver, record, device)
            phone.tap("候选包")
            partial = interrupt(phone, fault, receipt)
            assert staged(phone, partial) == raw[:SEGMENT]
            first, second = ranges(fault, receipt)
            assert first[0] == 0 and second == (SEGMENT, partial[4])
            print("PASS UI discovery and truncated segment discarded; committed offset is 262144", flush=True)

            fault.write_text(f"hold {receipt['deliveryId']} {SEGMENT}", encoding="ascii")
            phone.tap(CONTINUE)
            wait_for(lambda: len(ranges(fault, receipt)) == 3, "in-flight retry before process stop")
            assert ranges(fault, receipt)[-1] == second
            phone.shell("am", "force-stop", APP)
            # Simulate a write surviving before its corresponding SQLite commit.
            phone.shell("run-as", APP, "sh", "-c", f"'printf tail >> {staged_path(partial)}'")
            assert staged(phone, partial) == raw[:SEGMENT] + b"tail"
            fault.unlink()
            receiver.stop()

            with Console(home, "127.0.0.1", port, reply_fault=fault, task_store=store.root) as restarted:
                phone.launch()
                phone.open_project(PROJECT_NAME)
                phone.expect("插件包下载中断")
                phone.tap(CONTINUE)
                complete = wait_candidate(phone, receipt, "transferred", len(raw))
                phone.tap(CANDIDATE)
                phone.expect(COLLECTED)
                assert ranges(fault, receipt)[-1] == second and staged(phone, complete) == raw
                for _ in range(2):
                    phone.tap(REFRESH)
                    phone.expect(COLLECTED)
                assert len(candidate_rows(phone)) == 1 and len(ranges(fault, receipt)) == 4
                phone.tap("取消下载")
                phone.expect("已取消")
                cancelled = wait_candidate(phone, receipt, "cancelled")
                assert absent(phone, cancelled)
                print(f"PASS app and receiver restart, same offset and request ID, exact {len(raw)} ZIP bytes, deduplication", flush=True)

                cancel_offer = D3["publish"](restarted, record, device)
                cancelling = interrupt(phone, fault, cancel_offer)
                fault.write_text(f"hold {cancel_offer['deliveryId']} {SEGMENT}", encoding="ascii")
                phone.tap(CONTINUE)
                wait_for(lambda: len(ranges(fault, cancel_offer)) == 3, "in-flight cancellation")
                phone.tap("取消下载")
                wait_candidate(phone, cancel_offer, "cancelled")
                assert absent(phone, cancelling)
                fault.unlink()
                phone.expect(REFRESH)
                print("PASS in-flight cancellation removes the staged file", flush=True)

                revoke_offer = D3["publish"](restarted, record, device)
                revoked = interrupt(phone, fault, revoke_offer)
                restarted.command(f"delivery revoke {uuid4()} {revoke_offer['deliveryId']}")
                phone.tap(REFRESH)
                wait_candidate(phone, revoke_offer, "revoked")
                phone.expect("已撤销")
                assert absent(phone, revoked)

                request = D2["request"](record, restarted.pin, device_id, device["credentialId"])
                expiry = now() + timedelta(seconds=30)
                expiry_offer = publish_candidate(store, request, lambda *_: expiry)["receipt"]
                expired = interrupt(phone, fault, expiry_offer)
                wait_for(lambda: absent(phone, expired), "automatic cleanup at expiry", timeout=40)
                wait_candidate(phone, expiry_offer, "expired")
                phone.expect("已过期")

                pairing_offer = D3["publish"](restarted, record, device)
                pairing_revoked = interrupt(phone, fault, pairing_offer)
                restarted.command(f"revoke {device_id}")
                phone.tap(REFRESH)
                wait_candidate(phone, pairing_offer, "revoked")
                assert absent(phone, pairing_revoked)
                assert len(candidate_rows(phone)) == 5
                print("PASS download cancellation, offer revocation, expiry, and pairing revocation clean private files", flush=True)
                restarted.stop()
        finally:
            phone.adb("reverse", "--remove", route)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", default="emulator-5554")
    args = parser.parse_args()
    if not args.serial.startswith("emulator-"):
        parser.error("Stage D.4 acceptance uses an emulator")
    sdk = Path(os.environ.get("ANDROID_HOME") or Path(os.environ["LOCALAPPDATA"]) / "Android" / "Sdk")
    phone = AcceptancePhone(sdk / "platform-tools/adb.exe", args.serial)
    assert phone.shell("getprop", "sys.boot_completed").strip() == "1", "Start and unlock the emulator first"
    assert not phone.shell("pm", "list", "packages", APP).strip(), "Acceptance app is already installed"
    gradle = SCRIPTS.parent / "android-app"
    subprocess.run([str(gradle / "gradlew.bat"), ":app:assembleDebug", "-PstageA5Acceptance=true"], cwd=gradle, check=True)
    phone.adb("install", str(gradle / "app/build/outputs/apk/debug/app-debug.apk"))
    try:
        with TemporaryDirectory(prefix="stage-d4-android-") as temporary, patch.dict(
                Console.__init__.__globals__, REPLY_FAULTS=REPLY_FAULTS):
            acceptance(phone, Path(temporary))
    finally:
        phone.adb("uninstall", APP)


if __name__ == "__main__":
    main()
