"""Exercise a same-line host APK update through the Android system installer."""

import argparse
import json
import os
import runpy
import shutil
import ssl
import subprocess
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

from desktop_receiver import HostUpdate, running_receiver


ROOT = Path(__file__).resolve().parents[1]
REFRESH = runpy.run_path(str(ROOT / "scripts/verify-dialogue-refresh.py"))
A5, APP = REFRESH["A5"], REFRESH["APP"]


def build_apks(work):
    gradle = ROOT / "android-app"
    output = gradle / "app/build/outputs/apk/debug"
    command = [str(gradle / "gradlew.bat"), ":app:assembleDebug", "-PstageA5Acceptance=true"]
    subprocess.run(command, cwd=gradle, check=True)
    base = work / "base.apk"
    shutil.copyfile(output / "app-debug.apk", base)
    spec, = json.loads((output / "output-metadata.json").read_text(encoding="utf-8"))["elements"]
    major, minor, patch_number = map(int, spec["versionName"].split("."))
    version = f"{major}.{minor}.{patch_number + 1}"
    code = spec["versionCode"] + 1
    init = work / "patch.init.gradle"
    init.write_text(f"""
gradle.beforeProject {{ project ->
    project.pluginManager.withPlugin('com.android.application') {{
        project.androidComponents.finalizeDsl {{ android ->
            android.defaultConfig.versionCode = {code}
            android.defaultConfig.versionName = '{version}'
        }}
    }}
}}
""", encoding="utf-8")
    subprocess.run([*command, "--init-script", str(init)], cwd=gradle, check=True)
    update = work / "update.apk"
    shutil.copyfile(output / "app-debug.apk", update)
    return base, update


def version_code(phone):
    package_dump = phone.shell("dumpsys", "package", APP)
    return int(package_dump.split("versionCode=", 1)[1].split()[0])


def open_update(phone):
    phone.tap("打开会话菜单")
    phone.tap("设置")
    phone.tap("应用更新")


def confirmation_button(phone):
    return A5["wait_for"](
        lambda: next((node.get("text") for node in phone.nodes()
                      if node.get("text") in {"Update", "Install"}), None),
        "system update confirmation",
    )


def foreign_signer_apk(sdk, work, candidate):
    signer = sorted((sdk / "build-tools").glob("*/apksigner.bat"), reverse=True)[0]
    keys = work / "fixture.p12"
    fixture_password = "disposable-test"
    subprocess.run(["keytool", "-genkeypair", "-keystore", str(keys), "-storepass", fixture_password,
                    "-alias", "fixture", "-keyalg", "RSA", "-dname", "CN=Disposable test certificate",
                    "-validity", "30"], check=True)
    foreign = work / "foreign.apk"
    subprocess.run([str(signer), "sign", "--ks", str(keys), "--ks-pass", f"pass:{fixture_password}",
                    "--out", str(foreign), str(candidate)], check=True)
    return foreign


def verify(phone, home, base, candidate, foreign):
    with patch.dict(os.environ, LOCALAPPDATA=str(home)), running_receiver(
        "127.0.0.1", 0, generation_task_store=home / "tasks", host_update_apk=candidate,
    ) as server:
        port = server.server_address[1]
        address = f"https://127.0.0.1:{port}"
        # This loopback request deliberately sends no pairing credentials.
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        try:
            urlopen(f"{address}/v1/host-update", context=context, timeout=5)
        except HTTPError as error:
            assert error.code == 401
        else:
            raise AssertionError("Unpaired request received update metadata")
        mapping = f"tcp:{port}"
        phone.adb("reverse", "--no-rebind", mapping, mapping)
        try:
            phone.launch(developer_mode=True)
            REFRESH["register"](phone, address, server.receiver.fingerprint)
            pairing_before = phone.shell("run-as", APP, "sha256sum", "no_backup/desktop-link-v1")
            version_before = version_code(phone)
            update = server.host_update
            server.host_update = HostUpdate.load(base)
            open_update(phone)
            phone.expect("暂无新补丁。")
            server.host_update = replace(update, apk=bytes([update.apk[0] ^ 1]) + update.apk[1:])
            phone.tap("检查更新")
            phone.expect("下载并安装")
            phone.tap("下载并安装")
            phone.expect("Allow from this source")
            phone.tap("Allow from this source")
            phone.shell("input", "keyevent", "KEYCODE_BACK")
            phone.tap("下载并安装")
            phone.expect("下载内容的 SHA-256 校验失败，请重新下载。")
            assert version_code(phone) == version_before
            print("PASS update discovery, install-source permission and corrupt APK rejection")
            server.host_update = HostUpdate.load(foreign)
            phone.tap("下载并安装")
            phone.expect("电脑上的更新包已变更，请重新检查。")
            phone.tap("检查更新")
            phone.tap("下载并安装")
            phone.expect("APK 的签名与已安装应用不一致。")
            server.host_update = update
            phone.tap("下载并安装")
            phone.expect("电脑上的更新包已变更，请重新检查。")
            phone.tap("检查更新")
            phone.tap("下载并安装")
            confirmation_button(phone)
            phone.tap("Cancel")
            phone.expect("安装未完成，可重新检查或重试。")
            assert version_code(phone) == version_before
            phone.tap("下载并安装")
            phone.tap(confirmation_button(phone))
            A5["wait_for"](lambda: version_code(phone) == update.metadata["versionCode"], "updated APK", timeout=60)
            phone.launch(connected=address)
            assert phone.shell("run-as", APP, "sha256sum", "no_backup/desktop-link-v1") == pairing_before
            open_update(phone)
            phone.expect(f"当前版本 {update.metadata['versionName']}", "暂无新补丁。")
            print("PASS authenticated metadata, changed APK and signer rejection, installer cancellation, signed update and retained pairing")
        finally:
            phone.adb("reverse", "--remove", mapping)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    args = parser.parse_args()
    if not args.serial.startswith("emulator-"):
        parser.error("--serial must identify an Android emulator")
    sdk = Path(os.environ["ANDROID_HOME"])
    phone = A5["Android"](sdk / "platform-tools/adb.exe", args.serial)
    assert not phone.shell("pm", "list", "packages", APP).strip(), "Acceptance app already installed"
    with TemporaryDirectory(prefix="host-update-") as directory:
        home = Path(directory)
        base, update = build_apks(home)
        foreign = foreign_signer_apk(sdk, home, update)
        phone.adb("install", str(base))
        try:
            verify(phone, home, base, update, foreign)
        finally:
            phone.adb("uninstall", APP)


if __name__ == "__main__":
    main()
