"""Exercise automatic dialogue and task updates on an Android emulator."""

import argparse
import os
import runpy
import secrets
import subprocess
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import desktop_receiver
from task_runtime import TaskStore


ROOT = Path(__file__).resolve().parents[1]
B8 = runpy.run_path(str(ROOT / "scripts/verify-stage-b8.py"))
A5 = B8["A5"]
APP = A5["APP"]
BODY = "Fictional request for weekly notes."


def register(phone, address, fingerprint):
    phone.open_connection()
    phone.fill("电脑 HTTPS 地址", address)
    phone.fill("证书 SHA-256 指纹", fingerprint, chunk_size=16)
    phone.tap("注册首个账号")
    phone.fill("用户名", "refresh_fixture")
    phone.fill("密码", secrets.token_hex(12))
    phone.tap("注册并连接")
    phone.expect(f"上次连接成功 · {address}")
    phone.tap("返回会话")


def verify(phone, home):
    specs = home / "specs"
    tasks = TaskStore(home / "tasks")
    receiver = partial(desktop_receiver.Receiver, spec_store=specs)
    # Reserve control over task transitions so each stage is observable on the phone.
    generation = partial(desktop_receiver.AutomaticGeneration, runtime=home / "empty-runtime")
    listen = partial(desktop_receiver.running_receiver, "127.0.0.1", generation_task_store=tasks.root)
    reverse = None
    try:
        with (patch.dict(os.environ, LOCALAPPDATA=str(home)),
              patch.object(desktop_receiver, "Receiver", receiver),
              patch.object(desktop_receiver, "AutomaticGeneration", generation)):
            with listen(0) as server:
                port = server.server_address[1]
                port_mapping = f"tcp:{port}"
                phone.adb("reverse", "--no-rebind", port_mapping, port_mapping)
                reverse = port_mapping
                task_id = verify_stages(phone, home, specs, tasks, port, server.receiver.fingerprint)
            phone.adb("reverse", "--remove", reverse)
            reverse = None
            phone.expect("无法连接电脑，请检查网络和接收服务。")
            phone.expect("正在构建并验证插件")
            phone.shell("input", "keyevent", "KEYCODE_HOME")
            assert tasks.cancel(task_id)["status"] == "cancelled"
            with listen(port):
                phone.adb("reverse", "--no-rebind", port_mapping, port_mapping)
                reverse = port_mapping
                phone.shell("am", "start", "-W", "-n", f"{APP}/com.example.pluginhost.MainActivity")
                phone.expect("插件制作已取消", "规格已确认")
                phone.launch()
                phone.open_project(f"{BODY[:24]}…")
                phone.expect("助手回复", "收起回复", "规格已确认")
            print("PASS cached progress during a disconnect and automatic refresh on resume", flush=True)
    finally:
        if reverse is not None:
            phone.adb("reverse", "--remove", reverse)


def verify_stages(phone, home, specs, tasks, port, fingerprint):
    phone.launch(developer_mode=True)
    register(phone, f"https://127.0.0.1:{port}", fingerprint)
    phone.fill("输入插件需求", BODY)
    phone.tap("发送")
    phone.expect("规格会话等待补充")
    message = phone.outbox()[BODY]
    sequence = 0
    for answer in ("Keep weekly notes after restart", "Store notes locally"):
        question = B8["latest"](home, message, "desktop.question", after=sequence)
        phone.expect(question["question"])
        if sequence == 0:
            phone.tap("收起回复")
            nodes = phone.expect("展开回复", "补充信息")
            assert not any(phone.has_label(node, question["question"]) for node in nodes)
            phone.tap("展开回复")
            phone.expect(question["question"], "收起回复")
        phone.fill("补充信息", answer)
        phone.tap("提交回答")
        sequence = question["sequence"]
    review = B8["latest"](home, message, "desktop.review", after=sequence)
    phone.expect("规格等待审阅", review["summary"], "展开回复", "收起回复")
    B8["confirm_on_phone"](phone, home, specs, message, review)
    phone.expect("等待开始制作插件")
    task_id, = tasks.ready_tasks()
    assert tasks.transition(task_id, "generating")["ok"]
    phone.expect("正在生成插件")
    assert tasks.transition(task_id, "validating")["ok"]
    phone.expect("正在构建并验证插件")
    print("PASS automatic questions, collapsible replies, review, and task stages", flush=True)
    return task_id


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    args = parser.parse_args()
    sdk = Path(os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or
               Path(os.environ["LOCALAPPDATA"]) / "Android" / "Sdk")
    phone = A5["Android"](sdk / "platform-tools/adb.exe", args.serial)
    assert args.serial.startswith("emulator-")
    assert phone.shell("getprop", "sys.boot_completed").strip() == "1"
    assert not phone.shell("pm", "list", "packages", APP).strip(), "Acceptance app already installed"
    gradle = ROOT / "android-app"
    subprocess.run([str(gradle / "gradlew.bat"), ":app:assembleDebug", "-PstageA5Acceptance=true"],
                   cwd=gradle, check=True)
    phone.adb("install", str(gradle / "app/build/outputs/apk/debug/app-debug.apk"))
    try:
        with TemporaryDirectory(prefix="dialogue-refresh-") as directory:
            verify(phone, Path(directory))
    finally:
        phone.adb("uninstall", APP)


if __name__ == "__main__":
    main()
