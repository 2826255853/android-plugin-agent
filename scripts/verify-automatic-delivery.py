"""Verify phone confirmation through automatic desktop publication and Android installation."""

import argparse
import json
import os
import runpy
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import desktop_receiver
from automatic_generation import DEFAULT_RUNTIME
from dialogue_draft import MOCK_NOTES_REQUEST, mock_draft
from task_runtime import TaskStore


ROOT = Path(__file__).resolve().parents[1]
REFRESH = runpy.run_path(str(ROOT / "scripts/verify-dialogue-refresh.py"))
A5, B8, APP = (REFRESH[key] for key in ("A5", "B8", "APP"))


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


def verify(phone, acceptance_home):
    specs = acceptance_home / "specs"
    tasks = TaskStore(acceptance_home / "tasks")
    create_receiver = desktop_receiver.Receiver

    def isolated_receiver(*args, **kwargs):
        return create_receiver(*args, spec_store=specs, **kwargs)

    def generic_notes_draft(message):
        draft = mock_draft(message)
        if message == MOCK_NOTES_REQUEST:
            draft["goal"] = "在本机记录标题和正文。"
        return draft

    with (patch.dict(os.environ, LOCALAPPDATA=str(acceptance_home)),
          patch("model_boundary.mock_draft", generic_notes_draft),
          patch.object(desktop_receiver, "Receiver", isolated_receiver)):
        with desktop_receiver.running_receiver("127.0.0.1", 0, generation_task_store=tasks.root) as server:
            port = server.server_address[1]
            mapping = f"tcp:{port}"
            phone.adb("reverse", "--no-rebind", mapping, mapping)
            try:
                fingerprint = server.receiver.fingerprint
                phone.launch(developer_mode=True)
                REFRESH["register"](phone, f"https://127.0.0.1:{port}", fingerprint)
                phone.fill("输入插件需求", MOCK_NOTES_REQUEST)
                phone.tap("发送")
                phone.expect("规格等待审阅")
                message = phone.outbox()[MOCK_NOTES_REQUEST]
                review = B8["latest"](acceptance_home, message, "desktop.review")
                B8["confirm_on_phone"](phone, acceptance_home, specs, message, review)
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
            finally:
                phone.adb("reverse", "--remove", mapping)
        with desktop_receiver.running_receiver("127.0.0.1", port, generation_task_store=tasks.root):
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
                print("PASS automatic build, targeted publication, rediscovery on resume and confirmed Android installation")
            finally:
                phone.adb("reverse", "--remove", mapping)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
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
            verify(phone, Path(directory))
    finally:
        phone.adb("uninstall", APP)


if __name__ == "__main__":
    main()
