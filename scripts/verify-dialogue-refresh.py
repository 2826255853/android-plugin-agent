"""Exercise automatic dialogue and task updates on an Android emulator."""

import argparse
import os
import runpy
import secrets
import subprocess
import tkinter as tk
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import desktop_receiver
from desktop_console import DesktopConsole
from model_boundary import MockProvider, ProviderReply
from project_history import project_history
from task_runtime import TaskStore


ROOT = Path(__file__).resolve().parents[1]
B8 = runpy.run_path(str(ROOT / "scripts/verify-stage-b8.py"))
A5 = B8["A5"]
APP = A5["APP"]
BODY = "Fictional request for weekly notes."


class TimeoutOnce(MockProvider):
    def __init__(self):
        self.calls = 0

    def invoke(self, request, stop):
        self.calls += 1
        if self.calls == 2:
            return ProviderReply(None, None, "MODEL_TIMEOUT")
        return super().invoke(request, stop)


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
    receiver = desktop_receiver.Receiver
    model = TimeoutOnce()

    def fixture_receiver(*args, **kwargs):
        return receiver(*args, spec_store=specs, **{**kwargs, "providers": {"mock": model}})

    # Reserve control over task transitions so each stage is observable on the phone.
    generation = partial(desktop_receiver.AutomaticGeneration, runtime=home / "empty-runtime")
    listen = partial(desktop_receiver.running_receiver, "127.0.0.1", generation_task_store=tasks.root,
                     model_budget_nano_usd=60_000_000)
    reverse = None
    try:
        with (patch.dict(os.environ, LOCALAPPDATA=str(home)),
              patch.object(desktop_receiver, "Receiver", fixture_receiver),
              patch.object(desktop_receiver, "AutomaticGeneration", generation)):
            with listen(0) as server:
                port = server.server_address[1]
                port_mapping = f"tcp:{port}"
                phone.adb("reverse", "--no-rebind", port_mapping, port_mapping)
                reverse = port_mapping
                task_id = verify_stages(phone, home, specs, tasks, port, server.receiver)
            phone.adb("reverse", "--remove", reverse)
            reverse = None
            phone.expect("电脑连接中断", "助手 · 状态未知")
            phone.expect("无法连接电脑，请检查网络和接收服务。")
            phone.expect("正在构建并验证插件")
            phone.shell("input", "keyevent", "KEYCODE_HOME")
            assert tasks.cancel(task_id)["status"] == "cancelled"
            with listen(port):
                phone.adb("reverse", "--no-rebind", port_mapping, port_mapping)
                reverse = port_mapping
                phone.shell("am", "start", "-W", "-n", f"{APP}/com.example.pluginhost.MainActivity")
                phone.expect("电脑已连接", "助手 · 任务已取消", "插件制作已取消", "规格已确认")
                phone.launch()
                phone.open_project(f"{BODY[:24]}…")
                phone.expect("助手回复", "收起回复", "规格已确认")
            print("PASS cached progress during a disconnect and automatic refresh on resume", flush=True)
    finally:
        if reverse is not None:
            phone.adb("reverse", "--remove", reverse)


def verify_stages(phone, home, specs, tasks, port, receiver):
    phone.launch(developer_mode=True)
    register(phone, f"https://127.0.0.1:{port}", receiver.fingerprint)
    phone.tap("打开会话菜单")
    phone.tap("新建项目")
    phone.fill("项目名称", "Empty status fixture")
    phone.tap("创建")
    phone.expect("电脑已连接", "助手 · 待命")
    phone.tap("返回会话")
    phone.fill("输入插件需求", BODY)
    phone.tap("发送")
    phone.expect("规格会话等待补充", "助手 · 等你回复")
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
        if sequence == 0:
            phone.expect("重试请求", "助手 · 处理失败")
            phone.tap("重试请求")
            phone.expect("规格会话等待补充")
            assert phone.outbox() == {BODY: message}
        sequence = question["sequence"]
    review = B8["latest"](home, message, "desktop.review", after=sequence)
    phone.expect("规格等待审阅", "助手 · 等你确认方案", review["summary"], "展开回复", "收起回复")
    B8["confirm_on_phone"](phone, home, specs, message, review)
    phone.expect("助手 · 暂时无法制作插件", "电脑端构建环境不可用", "请到电脑端检查 QEMU 和隔离镜像。")
    task_id, = tasks.ready_tasks()
    assert tasks.transition(task_id, "generating")["ok"]
    receiver.automatic_generation.environment_unavailable = False
    phone.expect("助手 · 正在制作插件", "正在生成插件")
    assert tasks.transition(task_id, "validating")["ok"]
    phone.expect("助手 · 正在检查插件", "正在构建并验证插件")
    project_id = message["project_id"]
    for round_number in range(2):
        tasks.record_failure(task_id, "testing", "INTERACTION_TEST_FAILED")
        task = tasks.inspect(task_id)
        tasks.save_build(task_id, {"taskId": task_id, "specVersion": task["specVersion"], "specSha256": task["specSha256"],
                                   "ok": False, "deliverable": False, "stage": "testing", "code": "INTERACTION_TEST_FAILED"})
        if round_number == 0:
            assert tasks.begin_repair(task_id)["ok"]
            assert tasks.transition(task_id, "validating")["ok"]
    phone.expect("助手 · 任务已停止", "插件制作已停止",
                 "同一构建或测试错误重复出现。请在电脑端查看并修复问题，再点击「重新构建」。")
    retry_id = retry_from_console(tasks, specs, project_id)
    phone.expect("电脑端构建环境不可用")
    assert tasks.transition(retry_id, "generating")["ok"]
    phone.expect("正在生成插件")
    assert tasks.transition(retry_id, "validating")["ok"]
    phone.expect("正在构建并验证插件")
    print("PASS same-session model retry, desktop environment and build failure guidance, console rebuild and phone progress", flush=True)
    return retry_id


def retry_from_console(tasks, specs, project_id):
    root = tk.Tk()
    root.withdraw()
    with patch("desktop_console.DEFAULT_SPEC_STORE", specs):
        console = DesktopConsole(root, tasks.root)
        try:
            console.project.set(project_id)
            console.show_history(project_history(project_id, specs, tasks.root))
            assert console.retry_build_button.instate(["!disabled"])
            console.retry_build_button.invoke()

            def has_queued():
                root.update()
                return console.operation is None

            A5["wait_for"](has_queued, "rebuild queued from console")
            assert console.feedback.get() == "已排队重新构建，结果将回到手机原会话"
            assert console.retry_build_button.instate(["disabled"])
            retry_id, = tasks.ready_tasks()
            return retry_id
        finally:
            console.work.shutdown()
            console.tests.shutdown()
            root.destroy()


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
