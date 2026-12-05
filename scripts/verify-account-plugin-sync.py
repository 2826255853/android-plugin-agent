"""Verify account catalog convergence over HTTPS and optionally through Android."""

import argparse
import hashlib
import http.client
import io
import json
import os
import re
import runpy
import secrets
import shutil
import ssl
import subprocess
import zipfile
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from account_plugin_sync import PATH
from desktop_receiver import running_receiver
from plugin_package import build_package


ROOT = Path(__file__).resolve().parents[1]
A5 = runpy.run_path(str(ROOT / "scripts/verify-stage-a5.py"))
PLUGIN = "org.example.sync-fixture"
OTHER = "org.example.sync-second"
USERNAME = "syncfixture"


def fixture(plugin_id, title, version):
    with zipfile.ZipFile(ROOT / "plugin-protocol/fixtures/valid-minimal-v1.zip") as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    manifest = json.loads(files["manifest.json"])
    manifest.update(id=plugin_id, name=title, version=version)
    files["manifest.json"] = json.dumps(manifest).encode()
    return build_package(files)


def request(server, suffix="", body=None, pairing=None, status=200):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with closing(http.client.HTTPSConnection(*server.server_address, context=context, timeout=10)) as connection:
        connection.connect()
        assert hashlib.sha256(connection.sock.getpeercert(binary_form=True)).hexdigest() == server.receiver.fingerprint
        headers = {"Content-Type": "application/octet-stream"}
        if pairing:
            headers.update(Authorization=f"Bearer {pairing['credential']}",
                           **{"X-Credential-Id": pairing["credentialId"]})
        connection.request("GET" if body is None else "POST", PATH + suffix, body, headers)
        with connection.getresponse() as reply:
            data = reply.read()
            assert reply.getheader("Cache-Control") == "no-store"
            assert reply.status == status, (reply.status, status, data[:200])
            return data if reply.getheader("Content-Type") == "application/octet-stream" else json.loads(data)


def pair(server, password, device, action):
    return server.receiver.authenticate_account({
        "requestId": str(uuid4()), "deviceId": device, "deviceName": "Fictional test device",
        "clientKeyFingerprint": "a" * 64, "username": USERNAME, "password": password, "accountAction": action,
    })


def verify_https(listen, password, first, second):
    with listen(0) as server:
        port = server.server_address[1]
        a = pair(server, password, "test-device-a", "register")
        b = pair(server, password, "test-device-b", "login")
        bootstrap = request(server, pairing=a)
        assert bootstrap["plugins"] == [] and request(server, pairing=b) == bootstrap
        request(server, status=401)
        base = "/" + PLUGIN
        original = request(server, base + "/0/install", first, a)
        assert original["version"] == "1.0.0"
        assert request(server, f"{base}/1", pairing=b) == first
        assert request(server, base + "/0/install", first, a) == original
        request(server, base + "/1/install", first[:-5], a, status=422)
        updated = request(server, base + "/1/install", second, b)
        assert updated["version"] == "2.0.0" and updated["revision"] == 2
        request(server, base + "/1/remove", b"", a, status=409)
        rolled_back = request(server, base + "/2/rollback", first, a)
        assert rolled_back["version"] == "1.0.0"
        removed = request(server, base + "/3/remove", b"", b)
        assert removed["version"] is None and removed["revision"] == 4
        request(server, base + "/3", pairing=a, status=409)
        request(server, base + "/2/install", second, a, status=409)
        server.receiver.revoke("test-device-b", "user_requested")
        request(server, pairing=b, status=403)
    with listen(port) as server:
        catalog = request(server, pairing=a)
        assert catalog == {"accountId": bootstrap["accountId"], "plugins": [removed]}
        assert request(server, base + "/4/install", second, a)["revision"] == 5
    print("PASS HTTPS account scope, validation, retry, update, stale writes, rollback, removal, restart and revoke", flush=True)


class Android(A5["Android"]):
    def __init__(self, adb, serial, app):
        super().__init__(adb, serial)
        self.app = app

    def launch(self, *, cold=False):
        if cold:
            self.shell("am", "force-stop", self.app)
        self.shell("am", "start", "-W", "-n", f"{self.app}/com.example.pluginhost.MainActivity")

    def login(self, address, fingerprint, password, register):
        self.expect("打开会话菜单")
        self.set_developer_mode(True)
        self.open_connection()
        self.fill("电脑 HTTPS 地址", address)
        self.fill("证书 SHA-256 指纹", fingerprint, chunk_size=16)
        if register:
            self.tap("注册首个账号")
        self.fill("用户名", USERNAME)
        self.fill("密码", password, chunk_size=6)
        self.tap("注册并连接" if register else "登录并连接")
        try:
            self.expect(f"上次连接成功 · {address}")
        except AssertionError:
            labels = ("尚未配对", "用户名或密码不正确。", "密码长度需为 8 至 128 个字符。",
                      "登录并连接", "返回会话", "我的插件", "正在验证账号并连接电脑。", "试试这些灵感")
            visible = [label for label in labels if any(self.has_label(node, label) for node in self.nodes())]
            raise AssertionError(f"{self.app} did not finish account login, visible controls: {visible}") from None
        self.tap("返回会话")
        self.open_project("我的插件")

    def seed_legacy(self, work, blob):
        self.shell("am", "force-stop", self.app)
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            folder = "files/plugins/" + json.loads(archive.read("manifest.json"))["id"]
            self.shell("run-as", self.app, "mkdir", "-p", folder)
            for name in archive.namelist():
                local = work / name
                local.write_bytes(archive.read(name))
                remote = "/data/local/tmp/" + uuid4().hex
                self.adb("push", str(local), remote)
                try:
                    self.shell("run-as", self.app, "cp", remote, f"{folder}/{name}")
                finally:
                    self.shell("rm", remote)

    def version(self, plugin_id):
        path = f"files/plugins/{plugin_id}/manifest.json"
        if self.shell("run-as", self.app, "sh", "-c", f"'test -f {path} && echo present || true'").strip():
            return json.loads(self.shell("run-as", self.app, "cat", path))["version"]
        return None

    def remove_plugin(self, title, version):
        node = next(node for node in self.expect(f"{title}  {version}") if node.get("text") == f"{title}  {version}")
        top = int(re.findall(r"\d+", node.get("bounds"))[1])
        button = min(
            (item for item in self.nodes() if item.get("text") == "移除" and
             int(re.findall(r"\d+", item.get("bounds"))[1]) >= top),
            key=lambda item: int(re.findall(r"\d+", item.get("bounds"))[1]),
        )
        x1, y1, x2, y2 = map(int, re.findall(r"\d+", button.get("bounds")))
        self.shell("input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2))
        self.tap("移除安装资源")


def build_apks(work, adb, serial):
    gradle = ROOT / "android-app"
    output = gradle / "app/build/outputs/apk/debug/app-debug.apk"
    init = work / "sync.init.gradle"
    for suffix in (".syncone", ".synctwo"):
        app = "com.example.pluginhost" + suffix
        phone = Android(adb, serial, app)
        assert not phone.shell("pm", "list", "packages", app).strip(), f"{app} is already installed"
        init.write_text(f"""
gradle.beforeProject {{ project ->
    project.pluginManager.withPlugin('com.android.application') {{
        project.androidComponents.finalizeDsl {{ android ->
            android.buildTypes.debug.applicationIdSuffix = '{suffix}'
        }}
    }}
}}
""", encoding="utf-8")
        subprocess.run([str(gradle / "gradlew.bat"), ":app:assembleDebug", "--init-script", str(init)], cwd=gradle, check=True)
        copied = work / (suffix + ".apk")
        shutil.copyfile(output, copied)
        yield phone, copied


def verify_android(listen, password, first, second, work, serial):
    adb = Path(os.environ["ANDROID_HOME"]) / "platform-tools/adb.exe"
    (a, apk_a), (b, apk_b) = list(build_apks(work, adb, serial))
    wait = A5["wait_for"]
    installed = []
    mapping = None
    try:
        for phone, apk in ((a, apk_a), (b, apk_b)):
            phone.adb("install", str(apk))
            installed.append(phone)
        a.seed_legacy(work, first)
        b.seed_legacy(work, fixture(OTHER, "Second Fixture", "1.0.0"))
        with listen(0) as server:
            port = server.server_address[1]
            mapping = f"tcp:{port}"
            a.adb("reverse", "--no-rebind", mapping, mapping)
            address = f"https://127.0.0.1:{port}"
            a.launch()
            a.login(address, server.receiver.fingerprint, password, True)
            a.expect("插件已同步", "Sync Fixture  1.0.0")
            print("PASS first Android install published its pre-existing plugin", flush=True)
            b.launch()
            b.login(address, server.receiver.fingerprint, password, False)
            b.expect("Sync Fixture  1.0.0", "Second Fixture  1.0.0")
            a.launch()
            a.expect("Second Fixture  1.0.0")
            print("PASS two Android installs merged their pre-existing plugin kinds", flush=True)
        a.expect("插件同步暂不可用，将自动重试")
        a.seed_legacy(work, second)
        a.launch()
        a.open_project("我的插件")
        a.expect("Sync Fixture  2.0.0")
        with listen(port):
            a.expect("插件已同步")
            b.launch()
            b.expect("Sync Fixture  2.0.0")
            assert b.version(PLUGIN) == "2.0.0"
            b.remove_plugin("Sync Fixture", "2.0.0")
            b.expect("插件已同步")
            wait(lambda: b.version(PLUGIN) is None, "local removal")
            # Wait for the next poll to commit B's removal before resuming A.
            wait(lambda: b.shell("run-as", b.app, "cat", "shared_prefs/account_plugin_sync.xml")
                 .find(">3:</string>") >= 0, "removal acknowledged")
            a.launch()
            wait(lambda: a.version(PLUGIN) is None, "synced removal")
            a.expect("Second Fixture  1.0.0")
            a.launch(cold=True)
            a.open_project("我的插件")
            a.expect("插件已同步", "Second Fixture  1.0.0")
            assert a.version(PLUGIN) is None
            print("PASS Android offline upgrade, recovery after server restart, remote removal and cold start", flush=True)
    finally:
        if mapping is not None:
            a.adb("reverse", "--remove", mapping)
        for phone in installed:
            phone.adb("uninstall", phone.app)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", help="Android emulator serial for two independent test installs")
    args = parser.parse_args()
    if args.serial and not args.serial.startswith("emulator-"):
        parser.error("--serial must identify an Android emulator")
    password = "".join(secrets.choice("abcdef") for _ in range(18))
    first = fixture(PLUGIN, "Sync Fixture", "1.0.0")
    second = fixture(PLUGIN, "Sync Fixture", "2.0.0")
    with TemporaryDirectory(prefix="account-plugin-sync-") as directory:
        work = Path(directory)
        with patch.dict(os.environ, LOCALAPPDATA=str(work)):
            verify_https(lambda port: running_receiver("127.0.0.1", port, generation_task_store=work / "tasks"),
                         password, first, second)
        if args.serial:
            desktop = work / "android-receiver"
            desktop.mkdir()
            # Preserve the normal Gradle environment while building the two isolated APKs.
            @contextmanager
            def isolated_receiver(port):
                with patch.dict(os.environ, LOCALAPPDATA=str(desktop)), running_receiver(
                    "127.0.0.1", port, generation_task_store=desktop / "tasks",
                ) as server:
                    yield server
            verify_android(isolated_receiver, password, first, second, work, args.serial)


if __name__ == "__main__":
    main()
