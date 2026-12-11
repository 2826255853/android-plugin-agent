"""Verify phone confirmation through automatic desktop publication and Android installation."""

import argparse
import json
import os
import runpy
import subprocess
from dataclasses import replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import desktop_receiver
from automatic_generation import DEFAULT_RUNTIME
from dialogue_draft import MOCK_NOTES_REQUEST, mock_draft
from model_boundary import MockProvider
from task_runtime import TaskStore


ROOT = Path(__file__).resolve().parents[1]
REFRESH = runpy.run_path(str(ROOT / "scripts/verify-dialogue-refresh.py"))
A5, B8, APP = (REFRESH[key] for key in ("A5", "B8", "APP"))
BROKEN_JS = "\nconst = ;\n"
REPAIRED_JS = "\n/* LangChain repair acceptance */\n"


class RepairOnceProvider(MockProvider):
    def invoke(self, request, stop):
        reply = super().invoke(request, stop)
        candidate = json.loads(reply.content)
        patch_item, = candidate["patches"]
        failure = json.loads(request.input_text)["failure"]
        if failure["code"] == "INITIAL_GENERATION":
            patch_item["replacement"] += BROKEN_JS
        elif failure["code"] == "ISOLATION_WORKLOAD_FAILED" and failure["check"] == "isolated_build":
            assert BROKEN_JS in patch_item["replacement"]
            patch_item["replacement"] = patch_item["replacement"].replace(BROKEN_JS, REPAIRED_JS, 1)
        return replace(reply, content=json.dumps(candidate, ensure_ascii=False))


def published_receipt(store):
    with store._transaction() as db:
        status = db.execute("SELECT status, stop_code FROM tasks").fetchone()
        if status is not None:
            assert status["status"] not in {"failed", "stopped", "cancelled"}, tuple(status)
        offers = db.execute("SELECT receipt_json FROM candidate_deliveries").fetchall()
        if not offers:
            return None
        offer, = offers
        return json.loads(offer[0])


def verify(phone, acceptance_home, *, langchain_repair=False, langgraph=False):
    specs = acceptance_home / "specs"
    tasks = TaskStore(acceptance_home / "tasks")
    create_receiver = desktop_receiver.Receiver
    repair = langchain_repair or langgraph
    workflow = "langchain" if repair else "legacy"
    request = "Fictional request for a local weekly notes plugin." if langgraph else MOCK_NOTES_REQUEST
    listen = partial(desktop_receiver.running_receiver, "127.0.0.1", generation_task_store=tasks.root,
                     draft_workflow=workflow, dialogue_workflow="langgraph" if langgraph else "legacy",
                     generation_workflow="langgraph" if langgraph else workflow)

    def isolated_receiver(*args, **kwargs):
        return create_receiver(*args, spec_store=specs, **kwargs)

    def generic_notes_draft(message):
        draft = mock_draft(message)
        if message == MOCK_NOTES_REQUEST:
            draft["goal"] = "在本机记录标题和正文。"
        return draft

    with (patch.dict(os.environ, LOCALAPPDATA=str(acceptance_home)),
          patch("model_boundary.mock_draft", generic_notes_draft),
          patch("automatic_generation.MockProvider", RepairOnceProvider if repair else MockProvider),
          patch.object(desktop_receiver, "Receiver", isolated_receiver)):
        with listen(0) as server:
            port = server.server_address[1]
            mapping = f"tcp:{port}"
            phone.adb("reverse", "--no-rebind", mapping, mapping)
            try:
                fingerprint = server.receiver.fingerprint
                phone.launch(developer_mode=True)
                REFRESH["register"](phone, f"https://127.0.0.1:{port}", fingerprint)
                phone.fill("输入插件需求", request)
                phone.tap("发送")
                message = A5["wait_for"](lambda: phone.outbox().get(request), "phone outbox")
                sequence = 0
                if langgraph:
                    for answer in ("Keep weekly notes after restart", "Store notes locally"):
                        question = B8["latest"](acceptance_home, message, "desktop.question", after=sequence)
                        phone.expect("自定义要求（可留空）", "提交回答")
                        phone.fill("自定义要求（可留空）", answer)
                        phone.tap("提交回答")
                        sequence = question["sequence"]
                review = B8["latest"](acceptance_home, message, "desktop.review", after=sequence)
                phone.expect("审阅规格", "执行并自动构建")
                with tasks._transaction() as db:
                    assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
                B8["confirm_on_phone"](phone, acceptance_home, specs, message, review)
                submissions = B8["events"](acceptance_home, message, "phone")
                assert [event["type"] for event in submissions] == (
                    ["phone.answer", "phone.answer", "phone.confirm"] if langgraph else ["phone.confirm"])
                confirmation = submissions[-1]
                assert server.receiver.dialogue.submit(confirmation)["duplicate"]
                phone.shell("input", "keyevent", "KEYCODE_BACK")
                phone.expect("打开会话菜单")
                phone.shell("input", "keyevent", "KEYCODE_HOME")
                receipt = A5["wait_for"](lambda: published_receipt(tasks), "automatic offer", timeout=240)
                paired, = server.receiver.list_devices()
                assert receipt["deviceId"] == paired["deviceId"]
                assert receipt["credentialId"] == paired["credentialId"]
                assert receipt["projectId"] == message["project_id"]
                assert receipt["sourceFingerprint"] == fingerprint
                assert not tasks.pending_automatic_deliveries(fingerprint)
                with tasks._transaction() as db:
                    assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
                if repair:
                    task = tasks.inspect(receipt["taskId"])
                    if langgraph:
                        assert task["orchestration"] == "langgraph" and task["graphVersion"] == "production-v1"
                    assert task["repairRounds"] == 1
                    assert [build.get("code", "OK") for build in task["builds"]] == [
                        "ISOLATION_WORKLOAD_FAILED", "OK"]
                    assert [call["status"] for call in task["modelCalls"]] == ["settled", "settled"]
                    assert task["reservedMicros"] == 0
            finally:
                phone.adb("reverse", "--remove", mapping)
        with listen(port):
            phone.adb("reverse", "--no-rebind", mapping, mapping)
            try:
                phone.shell("am", "start", "-W", "-n", f"{APP}/com.example.pluginhost.MainActivity")
                phone.expect("有新插件可安装", "查看并安装")
                phone.tap("查看并安装")
                phone.expect("审阅候选包", "包大小与 SHA-256 校验通过", "清单所需能力", "导入")
                phone.expect(receipt["packageSha256"])
                before = phone.shell("run-as", APP, "ls", "files/plugins").splitlines()
                assert receipt["pluginId"] not in before
                phone.tap("导入")
                phone.expect("安装成功", "查看安装结果")
                assert published_receipt(tasks) == receipt
                if repair:
                    path = f"files/plugins/{receipt['pluginId']}/app.js"
                    installed = phone.adb("exec-out", "run-as", APP, "cat", path)
                    assert REPAIRED_JS.encode() in installed and BROKEN_JS.encode() not in installed
                    print("PASS LangChain initial patch, isolated build failure, one repair and installed source")
                print("PASS automatic build, targeted publication, rediscovery on resume and confirmed Android installation")
            finally:
                phone.adb("reverse", "--remove", mapping)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    workflows = parser.add_mutually_exclusive_group()
    workflows.add_argument("--langgraph", action="store_true",
                           help="exercise both graphs, with phone clarifications and one isolated repair")
    workflows.add_argument("--langchain-repair", action="store_true",
                        help="use LangChain workflows and repair an injected JavaScript syntax error once")
    args = parser.parse_args()
    sdk = Path(os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or
               Path(os.environ["LOCALAPPDATA"]) / "Android" / "Sdk")
    phone = A5["Android"](sdk / "platform-tools/adb.exe", args.serial)
    assert args.serial.startswith("emulator-")
    assert phone.shell("getprop", "sys.boot_completed").strip() == "1"
    assert (DEFAULT_RUNTIME / "qemu-runtime" / "qemu-system-x86_64.exe").is_file()
    assert (DEFAULT_RUNTIME / "image").is_dir()
    assert not phone.shell("pm", "list", "packages", APP).strip(), "Acceptance app already installed"
    gradle = ROOT / "android-app"
    subprocess.run([str(gradle / "gradlew.bat"), ":app:assembleDebug", "-PstageA5Acceptance=true"],
                   cwd=gradle, check=True)
    phone.adb("install", str(gradle / "app/build/outputs/apk/debug/app-debug.apk"))
    try:
        with TemporaryDirectory(prefix="automatic-delivery-") as directory:
            verify(phone, Path(directory), langchain_repair=args.langchain_repair, langgraph=args.langgraph)
    finally:
        phone.adb("uninstall", APP)


if __name__ == "__main__":
    main()
