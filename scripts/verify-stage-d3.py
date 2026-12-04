"""Verify authenticated candidate queries and downloads over the paired TLS connection."""

from __future__ import annotations

import argparse
import http.client
import os
import runpy
import subprocess
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import delivery_protocol
from desktop_receiver import now
from execution_isolation import SandboxConfig
from plugin_delivery import publish_candidate
from task_runtime import TaskStore, digest, encoded


SCRIPTS = Path(__file__).resolve().parent
D2 = runpy.run_path(str(SCRIPTS / "verify-stage-d2.py"))
A2 = D2["A2"]


def envelope(action, **fields):
    return {"deliveryVersion": 1, "type": f"delivery.{action}", "requestId": str(uuid4()), **fields}


def post(receiver, action, request, pairing):
    with closing(http.client.HTTPConnection(*receiver.address)) as connection:
        connection.sock = receiver.tls()
        headers = {"Content-Type": "application/json", "Accept-Encoding": "gzip"}
        if pairing:
            headers.update(Authorization=f"Bearer {pairing['credential']}", **{"X-Credential-Id": pairing["credentialId"]})
        connection.request("POST", f"/v1/delivery/{action}", body=encoded(request), headers=headers)
        with connection.getresponse() as reply:
            body = reply.read()
            assert reply.getheader("Cache-Control") == "no-store"
            if reply.status != 206:
                body = delivery_protocol.parse(body)
                assert body["requestId"] == request["requestId"]
            return reply.status, reply.headers, body


def publish(receiver, record, device):
    request = D2["request"](record, receiver.pin, device["deviceId"], device["credentialId"])
    reply = delivery_protocol.parse(encoded(receiver.command(D2["command"](request))))
    return reply["receipt"]


class NetworkTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="stage-d3-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.store = TaskStore(self.home / "tasks")
        self.record = D2["build"](self.store)
        self.project = self.record["projectId"]
        self.receiver = self.enterContext(self.console())
        self.pairing = self.pair(D2["DEVICE"])
        self.receipt = publish(self.receiver, self.record, self.pairing)
        self.lookup = envelope("lookup", projectId=self.project, deliveryId=self.receipt["deliveryId"])
        self.first = envelope("download", projectId=self.project, deliveryId=self.receipt["deliveryId"],
                              packageSha256=self.receipt["packageSha256"], offset=0, length=1)

    def console(self, port=0):
        return A2["Console"](self.home, "127.0.0.1", port, task_store=self.store.root)

    def pair(self, device_id):
        code = self.receiver.command("pair")["pairingCode"]
        request = A2["pairing_request"](code, device_id=device_id)
        return A2["pairing_decision"](self.receiver, request, "approve")

    def restart(self, *tokens):
        port = self.receiver.address[1]
        self.receiver.stop(*tokens)
        self.receiver = self.enterContext(self.console(port))

    def page(self, pairing, *, limit=20, after="", project=None):
        query = envelope("query", projectId=project or self.project, after=after, limit=limit)
        status, _, page = post(self.receiver, "query", query, pairing)
        self.assertEqual(200, status)
        scope = delivery_protocol.Scope(self.receiver.pin, pairing["deviceId"], pairing["credentialId"], query["projectId"])
        delivery_protocol.check_page(page, query, scope, now())
        return page

    def assert_error(self, status, code, action, request, pairing):
        actual, headers, body = post(self.receiver, action, request, pairing)
        self.assertEqual((status, "delivery.error", code), (actual, body["type"], body["code"]))
        self.assertIsNone(headers.get("Content-Range"))

    def segment(self, request):
        status, headers, data = post(self.receiver, "download", request, self.pairing)
        start, length = request["offset"], request["length"]
        self.assertEqual((206, length), (status, len(data)))
        expected = {"Content-Type": "application/octet-stream", "Content-Length": str(length),
                    "Content-Range": f"bytes {start}-{start + length - 1}/{self.receipt['sizeBytes']}",
                    "ETag": f'"{request["packageSha256"]}"', "X-Delivery-Id": request["deliveryId"],
                    "X-Delivery-Request-Id": request["requestId"]}
        for name, value in expected.items():
            self.assertEqual([value], headers.get_all(name))
        for name in ("Content-Encoding", "Transfer-Encoding", "Location"):
            self.assertIsNone(headers.get(name))
        return data

    def test_pages_and_byte_exact_download_across_restart(self):
        second = publish(self.receiver, self.record, self.pairing)
        first_page = self.page(self.pairing, limit=1)
        after = first_page["receipts"][0]["deliveryId"]
        self.assertTrue(first_page["hasMore"])
        last_page = self.page(self.pairing, limit=1, after=after)
        self.assertFalse(last_page["hasMore"])
        self.assertEqual(sorted([self.receipt, second], key=lambda entry: entry["deliveryId"]),
                         first_page["receipts"] + last_page["receipts"])
        part = self.segment(self.first)
        self.restart(self.pairing["credential"])
        self.assertEqual(part, self.segment(self.first))
        status, _, found = post(self.receiver, "lookup", self.lookup, self.pairing)
        self.assertEqual((200, "delivery.found", self.receipt), (status, found["type"], found["receipt"]))
        remaining = {**self.first, "requestId": str(uuid4()), "offset": 1, "length": self.receipt["sizeBytes"] - 1}
        data = part + self.segment(remaining)
        self.assertEqual(self.store.export_build(self.record["taskId"]).read_bytes(), data)
        self.assertEqual(self.record["packageSha256"], digest(data))
        self.receiver.stop(self.pairing["credential"])

    def test_other_device_wrong_project_and_missing_credentials(self):
        other = self.pair("fictional-other-device")
        self.assertEqual([], self.page(other)["receipts"])
        wrong_project = "fictional-other-project"
        self.assertEqual([], self.page(self.pairing, project=wrong_project)["receipts"])
        for action, request in (("lookup", self.lookup), ("download", self.first)):
            self.assert_error(404, "DELIVERY_NOT_FOUND", action, request, other)
            self.assert_error(404, "DELIVERY_NOT_FOUND", action, {**request, "projectId": wrong_project}, self.pairing)
            self.assert_error(401, "AUTH_REQUIRED", action, request, None)
            self.assert_error(401, "AUTH_REQUIRED", action, request,
                              {**other, "credentialId": self.pairing["credentialId"]})
        self.assert_error(400, "INVALID_REQUEST", "lookup", {**self.lookup, "deviceId": other["deviceId"]}, other)

    def test_refuses_bad_range_digest_and_crossed_route(self):
        for bounds in ({"offset": self.receipt["sizeBytes"]},
                       {"offset": self.receipt["sizeBytes"] - 1, "length": 2}):
            self.assert_error(416, "DELIVERY_RANGE_INVALID", "download", {**self.first, **bounds}, self.pairing)
        for invalid in ({"offset": -1}, {"length": 0}, {"length": delivery_protocol.MAX_SEGMENT_BYTES + 1}):
            self.assert_error(400, "INVALID_REQUEST", "download", {**self.first, **invalid}, self.pairing)
        self.assert_error(409, "DELIVERY_BINDING_MISMATCH", "download", {**self.first, "packageSha256": "0" * 64}, self.pairing)
        self.assert_error(400, "INVALID_REQUEST", "lookup", self.first, self.pairing)
        self.assert_error(400, "UNSUPPORTED_SCHEMA_VERSION", "lookup", {**self.lookup, "deliveryVersion": 2}, self.pairing)
        with self.store._transaction() as db:
            db.execute("UPDATE builds SET package = ? WHERE seq = ?", (b"damaged", self.record["buildId"]))
        self.assert_error(409, "DELIVERY_BINDING_MISMATCH", "download", self.first, self.pairing)

    def test_revocation_is_persistent_and_blocks_new_and_retried_segments(self):
        self.segment(self.first)
        request_id = str(uuid4())
        command = f"delivery revoke {request_id} {self.receipt['deliveryId']}"
        revoked = self.receiver.command(command)
        self.assertEqual("delivery.revoked", revoked["type"])
        self.restart(self.pairing["credential"])
        self.assertEqual(revoked, self.receiver.command(command))
        self.assertEqual("REQUEST_ID_CONFLICT", self.receiver.command(f"delivery revoke {request_id} {uuid4()}")["code"])
        self.assertEqual([], self.page(self.pairing)["receipts"])
        self.assert_error(410, "DELIVERY_REVOKED", "lookup", self.lookup, self.pairing)
        self.assert_error(410, "DELIVERY_REVOKED", "download", self.first, self.pairing)
        self.assert_error(410, "DELIVERY_REVOKED", "download", {**self.first, "offset": 1, "requestId": str(uuid4())}, self.pairing)
        self.assertEqual("revoked", self.receiver.command(f"delivery show {self.receipt['deliveryId']}")["status"])

    def test_pairing_revocation_and_rotation_block_old_offer(self):
        self.segment(self.first)
        self.receiver.command(f"revoke {self.pairing['deviceId']}")
        query = envelope("query", projectId=self.project, after="", limit=20)
        for action, request in (("query", query), ("lookup", self.lookup), ("download", self.first),
                                ("download", {**self.first, "offset": 1, "requestId": str(uuid4())})):
            self.assert_error(403, "DEVICE_REVOKED", action, request, self.pairing)
        replacement = self.pair(self.pairing["deviceId"])
        self.assertEqual([], self.page(replacement)["receipts"])
        self.assert_error(404, "DELIVERY_NOT_FOUND", "download", self.first, replacement)

    def test_expired_receipt_disappears_and_blocks_download_and_resume(self):
        request = D2["request"](self.record, self.receiver.pin, self.pairing["deviceId"], self.pairing["credentialId"])
        past = now() - timedelta(hours=25)
        expired = publish_candidate(self.store, request, lambda *_: now() + timedelta(days=1), clock=lambda: past)["receipt"]
        delivery_id = expired["deliveryId"]
        self.assertEqual([self.receipt], self.page(self.pairing)["receipts"])
        self.assert_error(410, "DELIVERY_EXPIRED", "lookup", {**self.lookup, "deliveryId": delivery_id}, self.pairing)
        for offset in (0, 1):
            request = {**self.first, "deliveryId": delivery_id, "offset": offset, "requestId": str(uuid4())}
            self.assert_error(410, "DELIVERY_EXPIRED", "download", request, self.pairing)
        self.assertEqual("expired", self.receiver.command(f"delivery show {delivery_id}")["status"])


def android_acceptance(serial: str, config: SandboxConfig) -> None:
    a5 = runpy.run_path(str(SCRIPTS / "verify-stage-a5.py"))
    sdk = Path(os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or
               Path(os.environ["LOCALAPPDATA"]) / "Android" / "Sdk")
    phone = a5["Android"](sdk / "platform-tools/adb.exe", serial)
    app = a5["APP"]
    test_app = app + ".test"
    assert phone.shell("getprop", "sys.boot_completed").strip() == "1", "Start and unlock the emulator first"
    for package in (app, test_app):
        assert not phone.shell("pm", "list", "packages", package).strip(), "Acceptance app is already installed"
    gradle = SCRIPTS.parent / "android-app"
    subprocess.run([str(gradle / "gradlew.bat"), ":app:assembleDebug", ":app:assembleDebugAndroidTest",
                    "-PstageA5Acceptance=true"], cwd=gradle, check=True)
    installed = []
    reverse = None
    try:
        for package, apk in ((app, "debug/app-debug.apk"), (test_app, "androidTest/debug/app-debug-androidTest.apk")):
            phone.adb("install", str(gradle / "app/build/outputs/apk" / apk))
            installed.append(package)
        with TemporaryDirectory(prefix="stage-d3-android-") as scratch:
            home = Path(scratch)
            store = TaskStore(home / "tasks")
            record = D2["build"](store, config)
            assert digest(store.export_build(record["taskId"]).read_bytes()) == record["packageSha256"]
            console = A2["Console"]
            phone.launch(developer_mode=True)
            with console(home, "127.0.0.1", task_store=store.root) as receiver:
                port = receiver.address[1]
                route = f"tcp:{port}"
                phone.adb("reverse", "--no-rebind", route, route)
                reverse = route
                codes = []
                device_id = a5["pair"](phone, receiver, codes, address=f"https://127.0.0.1:{port}")
                device, = receiver.command("devices")
                assert device["deviceId"] == device_id and device["status"] == "paired"
                receipt = publish(receiver, record, device)
                receiver.stop(*codes)
            with console(home, "127.0.0.1", port, task_store=store.root) as receiver:
                result = phone.shell("am", "instrument", "-w", "-e", "stageD3Project", receipt["projectId"],
                                     "-e", "stageD3Delivery", receipt["deliveryId"], "-e", "stageD3Hash", record["packageSha256"],
                                     f"{test_app}/com.example.pluginhost.Stage15Instrumentation")
                print(result.strip())
                assert "STAGE D.3 PASSED" in result
                receiver.stop()
        api = phone.shell("getprop", "ro.build.version.sdk").strip()
        print(f"PASS Android API {api} paired query, lookup and ZIP segments matching the C.7 record after receiver restart")
    finally:
        if reverse is not None:
            phone.adb("reverse", "--remove", reverse)
        for package in reversed(installed):
            phone.adb("uninstall", package)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--android", action="store_true")
    parser.add_argument("--serial", default="emulator-5554")
    parser.add_argument("--qemu", type=Path)
    parser.add_argument("--image", type=Path)
    args, remaining = parser.parse_known_args()
    if args.android:
        if not args.serial.startswith("emulator-") or not args.qemu or not args.image:
            parser.error("--android requires an emulator serial, --qemu and --image")
        android_acceptance(args.serial, SandboxConfig.load(args.qemu.resolve(), args.image.resolve()))
    else:
        unittest.main(argv=[__file__, *remaining], verbosity=2)
