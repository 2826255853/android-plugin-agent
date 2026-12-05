"""Verify desktop candidate publication, with optional emulator pairing and C.4 execution."""

from __future__ import annotations

import argparse
import json
import os
import runpy
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import delivery_protocol
from execution_isolation import SandboxConfig
from plugin_delivery import DeliveryError, artifact_record, export_candidate, inspect_candidate, publish_candidate
from plugin_generation import INTERACTION_PASS, GenerationPipeline
from task_runtime import TaskStore, digest, encoded


SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
A2 = runpy.run_path(str(SCRIPTS / "verify-stage-a2.py"))
SPEC = json.loads((ROOT / "desktop-spec/examples/quick-notes-v1.json").read_text(encoding="utf-8"))
NOW = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
DEVICE = "fictional-emulator"
CREDENTIAL = "6c09ad04-eb4c-4238-901a-d2517ce7ca48"


def pass_isolation(_config, profile, _files, **_kwargs):
    return {"code": "OK", "exitCode": 0, "output": INTERACTION_PASS if profile == "preview" else ""}


def build(store: TaskStore, config: SandboxConfig | None = None, *,
          project_id=SPEC["projectId"], delivery_target=None) -> dict:
    spec = {**SPEC, "status": "confirmed", "projectId": project_id}
    task = store.bind_confirmed_spec(spec, confirmation_event_id=str(uuid4()),
                                     expected_sha256=digest(encoded(spec)), max_cost_micros=100_000,
                                     delivery_target=delivery_target)
    task_id = task["taskId"]
    if config is None:
        config = SandboxConfig(Path("qemu.exe"), Path("image"), "0" * 64, "0" * 64)
        with patch("plugin_generation.run_isolated", side_effect=pass_isolation):
            report = GenerationPipeline(store, config).run(task_id)
    else:
        report = GenerationPipeline(store, config).run(task_id)
    assert report["ok"], report
    return artifact_record(store, report["artifact"]["sha256"], task_id=task_id)


def request(record, fingerprint="a" * 64, device=DEVICE, credential=CREDENTIAL) -> dict:
    return {
        "deliveryVersion": 1, "type": "delivery.publish", "requestId": str(uuid4()),
        "sourceFingerprint": fingerprint, "deviceId": device, "credentialId": credential,
        **{key: record[key] for key in ("projectId", "taskId", "buildId", "packageSha256")},
    }


def command(req: dict) -> str:
    keys = ("requestId", "projectId", "deviceId", "credentialId", "taskId", "buildId", "packageSha256")
    return "delivery publish " + " ".join(str(req[key]) for key in keys)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="stage-d2-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = TaskStore(self.root / "tasks")
        self.record = build(self.store)
        self.request = request(self.record)

    def publish(self, req=None, *, expiry=NOW + timedelta(days=2)):
        return publish_candidate(self.store, req or self.request, lambda *_: expiry, clock=lambda: NOW)

    def assert_empty(self):
        with self.store._transaction() as db:
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM candidate_deliveries").fetchone()[0])

    def test_concurrent_retries_persist_one_immutable_receipt_and_exact_zip(self):
        original = self.store.export_build(self.record["taskId"])
        expected = original.read_bytes()
        original.write_bytes(b"fictional changed export")
        with ThreadPoolExecutor(max_workers=4) as executor:
            replies = list(executor.map(lambda _: self.publish(), range(8)))
        self.assertTrue(all(reply == replies[0] for reply in replies))
        receipt = delivery_protocol.parse(encoded(replies[0]))["receipt"]
        receipt_id = receipt["deliveryId"]
        with self.store._transaction() as db:
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM candidate_deliveries").fetchone()[0])
        reopened = TaskStore(self.store.root)
        self.assertEqual(receipt, inspect_candidate(reopened, receipt_id, now=NOW)["receipt"])
        output = self.root / "recovered.zip"
        exported = export_candidate(reopened, receipt_id, output)
        self.assertEqual(expected, output.read_bytes())
        self.assertEqual(receipt["packageSha256"], exported["packageSha256"])
        state = reopened.inspect(self.record["taskId"])
        self.assertEqual(("built", False), (state["status"], state["deliverable"]))
        with self.assertRaisesRegex(DeliveryError, "REQUEST_ID_CONFLICT"):
            self.publish({**self.request, "credentialId": str(uuid4())})
        with self.assertRaisesRegex(DeliveryError, "DELIVERY_DESTINATION_EXISTS"):
            export_candidate(reopened, receipt_id, output)

    def test_expiry_is_bounded_and_does_not_replace_prior_receipt(self):
        first = self.publish()
        expiry = NOW + timedelta(minutes=15)
        new_request = {**self.request, "requestId": str(uuid4())}
        receipt = self.publish(new_request, expiry=expiry)["receipt"]
        self.assertNotEqual(first["receipt"]["deliveryId"], receipt["deliveryId"])
        self.assertEqual(NOW + timedelta(days=1), datetime.fromisoformat(first["receipt"]["expiresAt"]))
        self.assertEqual(expiry, datetime.fromisoformat(receipt["expiresAt"]))
        self.assertEqual("offered", inspect_candidate(self.store, receipt["deliveryId"], now=NOW)["status"])
        state = inspect_candidate(self.store, receipt["deliveryId"], now=expiry)
        self.assertEqual(("expired", receipt["expiresAt"]), (state["status"], state["stateAt"]))
        self.assertEqual(receipt, self.publish(new_request)["receipt"])
        self.assertEqual(state, inspect_candidate(TaskStore(self.store.root), receipt["deliveryId"], now=expiry))

    def test_project_task_build_and_digest_mismatch_do_not_publish(self):
        for changes in (
            {"projectId": "fictional-other"}, {"taskId": "task-" + "f" * 32}, {"packageSha256": "0" * 64},
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(DeliveryError, "DELIVERY_BINDING_MISMATCH"):
                self.publish({**self.request, **changes})
        with self.assertRaisesRegex(DeliveryError, "BUILD_NOT_AVAILABLE"):
            self.publish({**self.request, "buildId": self.request["buildId"] + 1})
        self.assert_empty()

    def test_explicit_build_selects_snapshot_when_two_builds_share_zip_digest(self):
        spec = {**SPEC, "status": "confirmed"}
        other = self.store.create(spec, max_cost_micros=100_000)
        config = SandboxConfig(Path("qemu.exe"), Path("image"), "0" * 64, "0" * 64)
        with patch("plugin_generation.run_isolated", side_effect=pass_isolation):
            report = GenerationPipeline(self.store, config).run(other["taskId"])
        self.assertTrue(report["ok"])
        self.assertEqual(self.record["packageSha256"], report["artifact"]["sha256"])
        with self.assertRaisesRegex(DeliveryError, "ARTIFACT_HASH_AMBIGUOUS"):
            artifact_record(self.store, self.record["packageSha256"])
        self.assertEqual(self.record, artifact_record(self.store, self.record["packageSha256"],
                                                      task_id=self.record["taskId"]))
        receipt = self.publish()["receipt"]
        self.assertEqual(self.record["taskId"], receipt["taskId"])
        self.assertEqual(self.record["buildId"], receipt["buildId"])

    def test_failure_or_static_only_build_cannot_publish(self):
        spec = {**SPEC, "status": "confirmed"}
        failed = self.store.create(spec, max_cost_micros=100_000)
        config = SandboxConfig(Path("qemu.exe"), Path("image"), "0" * 64, "0" * 64)
        with patch("plugin_generation.run_isolated", return_value={"code": "ISOLATION_WORKLOAD_FAILED"}):
            self.assertFalse(GenerationPipeline(self.store, config).run(failed["taskId"])["ok"])
        static_only = self.store.create(spec, max_cost_micros=100_000)
        self.assertTrue(GenerationPipeline(self.store).run(static_only["taskId"])["ok"])
        for task in (failed, static_only):
            with self.store._transaction() as db:
                row = db.execute("SELECT seq FROM builds WHERE task_id = ?", (task["taskId"],)).fetchone()
            with self.subTest(task=task["taskId"]), self.assertRaisesRegex(DeliveryError, "BUILD_NOT_AVAILABLE"):
                self.publish({**self.request, "taskId": task["taskId"], "buildId": row["seq"]})
        self.assert_empty()

    def test_missing_or_failed_report_checks_and_confirmation_mismatch(self):
        report = self.record["report"]
        cases = (
            ({**report, "packaging": {**report["packaging"], "deterministic": False}}, "BUILD_NOT_AVAILABLE"),
            ({**report, "staticChecks": []}, "BUILD_NOT_AVAILABLE"),
            ({**report, "checks": []}, "BUILD_NOT_AVAILABLE"),
            ({**report, "isolatedChecks": {"build": report["isolatedChecks"]["build"]}}, "BUILD_NOT_AVAILABLE"),
            ({**report, "isolatedChecks": {**report["isolatedChecks"],
                                          "preview": {"code": "OK", "exitCode": 0, "output": "FAIL"}}},
             "BUILD_NOT_AVAILABLE"),
            ({**report, "confirmationEventId": str(uuid4())}, "DELIVERY_BINDING_MISMATCH"),
            ({**report, "projectId": "fictional-other"}, "DELIVERY_BINDING_MISMATCH"),
        )
        for modified, expected in cases:
            with self.store._transaction() as db:
                db.execute("UPDATE builds SET report_json = ? WHERE seq = ?",
                           (encoded(modified).decode(), self.record["buildId"]))
            with self.subTest(expected=expected), self.assertRaisesRegex(DeliveryError, expected):
                self.publish()
        self.assert_empty()

    def test_refuses_expired_pairing_at_boundary(self):
        with self.assertRaisesRegex(DeliveryError, "AUTH_REQUIRED"):
            self.publish(expiry=NOW)
        self.assert_empty()

    def test_console_checks_pairing_and_recovers_after_service_restart(self):
        if os.name != "nt":
            self.skipTest("receiver TLS and pairing storage use Windows DPAPI")
        console = A2["Console"]
        with console(self.root, "127.0.0.1", task_store=self.store.root) as receiver:
            pairing = lambda: A2["pairing_decision"](
                receiver, A2["pairing_request"](receiver.command("pair")["pairingCode"], device_id=DEVICE), "approve")
            old_pair = pairing()
            active_pair = pairing()
            req = request(self.record, receiver.pin, DEVICE, active_pair["credentialId"])
            self.assertEqual(req["credentialId"], receiver.command("devices")[0]["credentialId"])
            for changes, expected in (
                ({"deviceId": "fictional-other"}, "AUTH_REQUIRED"),
                ({"credentialId": str(uuid4())}, "AUTH_REQUIRED"),
                ({"credentialId": old_pair["credentialId"]}, "DEVICE_REVOKED"),
            ):
                reply = receiver.command(command({**req, **changes}))
                self.assertEqual((req["requestId"], expected), (reply["requestId"], reply["code"]))
            self.assert_empty()
            published = receiver.command(command(req))
            receipt = delivery_protocol.parse(encoded(published))["receipt"]
            self.assertEqual(receiver.pin, receipt["sourceFingerprint"])
            receiver.stop(old_pair["credential"], active_pair["credential"])
        with console(self.root, "127.0.0.1", task_store=self.store.root) as receiver:
            self.assertEqual(published, receiver.command(command(req)))
            shown = receiver.command(f"delivery show {receipt['deliveryId']}")
            self.assertEqual(("offered", receipt), (shown["status"], shown["receipt"]))
            receiver.stop()

    def test_startup_publishes_pending_build_once_for_the_original_credential(self):
        if os.name != "nt":
            self.skipTest("receiver TLS and pairing storage use Windows DPAPI")
        console = A2["Console"]
        with console(self.root, "127.0.0.1", task_store=self.store.root) as receiver:
            def pair():
                code = receiver.command("pair")["pairingCode"]
                return A2["pairing_decision"](receiver, A2["pairing_request"](code, device_id=DEVICE), "approve")

            old = pair()
            current = pair()
            fingerprint = receiver.pin
            receiver.stop(old["credential"], current["credential"])

        original = {"requestId": str(uuid4()), "sourceFingerprint": fingerprint,
                    "deviceId": DEVICE, "credentialId": old["credentialId"]}
        target = {**original, "requestId": str(uuid4()), "credentialId": current["credentialId"]}
        build(self.store, project_id="revoked-delivery", delivery_target=original)
        record = build(self.store, project_id="active-delivery", delivery_target=target)
        self.assert_empty()
        self.assertEqual(2, len(self.store.pending_automatic_deliveries(fingerprint)))
        self.assertEqual([], self.store.pending_automatic_deliveries("f" * 64))
        with console(self.root, "127.0.0.1", task_store=self.store.root) as receiver:
            deadline = time.monotonic() + 10
            while self.store.pending_automatic_deliveries(fingerprint) and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual([], self.store.pending_automatic_deliveries(fingerprint))
            receiver.stop()
        with console(self.root, "127.0.0.1", task_store=self.store.root) as receiver:
            with self.store._transaction() as db:
                offer, = db.execute("SELECT request_id, receipt_json FROM candidate_deliveries").fetchall()
                rejected = db.execute("SELECT failure_code FROM automatic_delivery_targets WHERE request_id = ?",
                                      (original["requestId"],)).fetchone()
            receipt = delivery_protocol.parse(offer["receipt_json"])
            self.assertEqual("DEVICE_REVOKED", rejected[0])
            self.assertEqual(target["requestId"], offer["request_id"])
            self.assertEqual((target["credentialId"], record["buildId"]),
                             (receipt["credentialId"], receipt["buildId"]))
            receiver.stop()


def android_acceptance(serial: str, config: SandboxConfig) -> None:
    a5 = runpy.run_path(str(SCRIPTS / "verify-stage-a5.py"))
    sdk = Path(os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or
               Path(os.environ["LOCALAPPDATA"]) / "Android" / "Sdk")
    phone = a5["Android"](sdk / "platform-tools/adb.exe", serial)
    app = a5["APP"]
    assert phone.shell("getprop", "sys.boot_completed").strip() == "1", "Start and unlock the emulator first"
    assert not phone.shell("pm", "list", "packages", app).strip(), "Acceptance app is already installed"
    gradle = ROOT / "android-app"
    subprocess.run([str(gradle / "gradlew.bat"), ":app:assembleDebug", "-PstageA5Acceptance=true"],
                   cwd=gradle, check=True)
    phone.adb("install", str(gradle / "app/build/outputs/apk/debug/app-debug.apk"))
    reverse = None
    try:
        with TemporaryDirectory(prefix="stage-d2-android-") as scratch:
            home = Path(scratch)
            store = TaskStore(home / "tasks")
            console = A2["Console"]
            codes = []
            phone.launch(developer_mode=True)
            with console(home, "127.0.0.1", task_store=store.root) as receiver:
                port = receiver.address[1]
                candidate_reverse = f"tcp:{port}"
                phone.adb("reverse", "--no-rebind", candidate_reverse, candidate_reverse)
                reverse = candidate_reverse
                device_id = a5["pair"](phone, receiver, codes, address=f"https://127.0.0.1:{port}")
                device = receiver.command("devices")[0]
                assert device["deviceId"] == device_id and device["status"] == "paired"
                record = build(store, config)
                req = request(record, receiver.pin, device_id, device["credentialId"])
                published = delivery_protocol.parse(encoded(receiver.command(command(req))))
                receipt = published["receipt"]
                assert receipt["deviceId"] == device_id and receipt["credentialId"] == device["credentialId"]
                receiver.stop(*codes)
            with console(home, "127.0.0.1", port, task_store=store.root) as receiver:
                assert receiver.command(command(req)) == published
                shown = receiver.command(f"delivery show {receipt['deliveryId']}")
                assert shown["status"] == "offered" and shown["receipt"] == receipt
                output = home / "recovered.zip"
                subprocess.run(
                    [sys.executable, str(SCRIPTS / "plugin_delivery.py"), "--store", str(store.root),
                     "export-candidate", receipt["deliveryId"], "--output", str(output)],
                    check=True, capture_output=True,
                )
                assert digest(output.read_bytes()) == receipt["packageSha256"]
                assert output.read_bytes() == store.export_build(record["taskId"]).read_bytes()
                receiver.stop()
        api = phone.shell("getprop", "ro.build.version.sdk").strip()
        print(f"PASS Android API {api} pairing, C.4 build, targeted publication, restart, and byte-identical ZIP")
    finally:
        if reverse is not None:
            phone.adb("reverse", "--remove", reverse)
        phone.adb("uninstall", app)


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
