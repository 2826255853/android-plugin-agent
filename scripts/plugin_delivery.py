"""Local package handoff and candidate publication from trusted task snapshots."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
import zipfile
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Any, Callable

import delivery_protocol
from message_protocol import ProtocolError, UUID
from plugin_generation import INTERACTION_PASS, TEMPLATE_VERSION, TEMPLATES, GenerationError, run_static_tests
from plugin_package import MAX_ZIP_BYTES, PackageError, validate_package
from task_runtime import DEFAULT_STORE, FILE_BYTES, TASK_ID, TaskError, TaskStore, digest, encoded, no_links


class DeliveryError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def require(condition: Any, code: str) -> None:
    if not condition:
        raise DeliveryError(code)


def candidate(store: TaskStore, task_id: str) -> tuple[dict[str, Any], bytes]:
    """Recheck the retained successful build, not an editable exported ZIP."""
    with store._transaction() as db:
        task = store._task(db, task_id)
        require(task["status"] == "built", "BUILD_NOT_AVAILABLE")
        row = db.execute("SELECT seq, report_json, package FROM builds WHERE task_id = ? "
                         "AND package IS NOT NULL ORDER BY seq DESC LIMIT 1", (task_id,)).fetchone()
        require(row is not None, "BUILD_NOT_AVAILABLE")
        report = json.loads(row["report_json"])
        spec = json.loads(task["spec_json"])
        payload = bytes(row["package"])
        require(report.get("ok") is True and report.get("status") == "built"
                and report.get("stage") == "complete" and report.get("deliverable") is False
                and report.get("taskId") == task_id
                and report.get("specSha256") == task["spec_sha256"] == digest(encoded(spec))
                and report.get("specVersion") == task["spec_version"] == spec["version"]
                and task["project_id"] == spec["projectId"]
                and report.get("templateVersion") in {value[1] for value in TEMPLATES.values()},
                "BUILD_BINDING_MISMATCH")
        require(report.get("artifact", {}).get("sha256") == digest(payload)
                and report["artifact"].get("sizeBytes") == len(payload), "PACKAGE_HASH_MISMATCH")
        manifest, manifest_hash = _checked_package(payload, report, spec)
        receipt = {
            "deliveryVersion": 1, "purpose": "local-development-import", "deliverable": False,
            "taskId": task_id, "projectId": task["project_id"], "buildId": row["seq"],
            "specVersion": task["spec_version"], "specSha256": task["spec_sha256"],
            "templateVersion": report["templateVersion"], "checks": report["checks"],
            "pluginId": manifest["id"], "pluginName": manifest["name"], "pluginVersion": manifest["version"],
            "manifestSha256": manifest_hash,
            "packageFile": f"{manifest['id']}-{manifest['version']}.zip",
            "packageSha256": digest(payload), "sizeBytes": len(payload),
        }
        return receipt, payload


def _checked_package(payload: bytes, report: dict, spec: dict) -> tuple[dict, str]:
    manifest = validate_package(payload, "org.generated." + spec["projectId"])
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    hashes = {name: digest(raw) for name, raw in files.items()}
    require(report.get("files") == hashes and report.get("sourceSha256") == digest(encoded(hashes)),
            "BUILD_BINDING_MISMATCH")
    require(report.get("checks") == run_static_tests(files, spec), "BUILD_CHECKS_MISMATCH")
    return manifest, hashes["manifest.json"]


def _bounded_read(path: Path, maximum: int) -> bytes:
    no_links(path)
    with path.open("rb") as stream:
        data = stream.read(maximum + 1)
    require(len(data) <= maximum, "DELIVERY_LIMIT_EXCEEDED")
    return data


def verify_delivery(store: TaskStore, task_id: str, directory: Path) -> dict[str, Any]:
    expected, payload = candidate(store, task_id)
    directory = Path(os.path.abspath(directory))
    no_links(directory)
    require(directory.is_dir(), "DELIVERY_NOT_FOUND")
    require({p.name for p in directory.iterdir()} == {"delivery.json", expected["packageFile"]},
            "DELIVERY_FILES_MISMATCH")
    # Exact canonical receipt bytes reject duplicate keys and altered qualification
    # claims without interpreting a sidecar as an independent trust authority.
    require(_bounded_read(directory / "delivery.json", FILE_BYTES) == encoded(expected) + b"\n",
            "RECEIPT_MISMATCH")
    require(_bounded_read(directory / expected["packageFile"], MAX_ZIP_BYTES) == payload,
            "PACKAGE_HASH_MISMATCH")
    return expected


def export_delivery(store: TaskStore, task_id: str, directory: Path) -> dict[str, Any]:
    receipt, payload = candidate(store, task_id)
    directory = Path(os.path.abspath(directory))
    no_links(directory)
    if directory.exists():
        return verify_delivery(store, task_id, directory)
    directory.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".delivery-", dir=directory.parent))
    try:
        (temporary / receipt["packageFile"]).write_bytes(payload)
        (temporary / "delivery.json").write_bytes(encoded(receipt) + b"\n")
        # Publish both files together; no existing destination is overwritten.
        temporary.rename(directory)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return receipt


def _artifact_snapshot(
    db: sqlite3.Connection, package_sha256: str, *, build_id: int | None = None, task_id: str | None = None,
) -> tuple[dict, bytes, dict]:
    require(re.fullmatch(r"[0-9a-f]{64}", package_sha256) is not None, "INVALID_PACKAGE_HASH")
    match = None
    conditions = ["b.package IS NOT NULL"]
    parameters = []
    if build_id is not None:
        conditions.append("b.seq = ?")
        parameters.append(build_id)
    if task_id is not None:
        require(TASK_ID.fullmatch(task_id), "INVALID_TASK_ID")
        conditions.append("t.id = ?")
        parameters.append(task_id)
    rows = db.execute(
        "SELECT b.seq, b.report_json, b.package, t.id, t.project_id, t.spec_version, t.spec_sha256,"
        " t.spec_json, t.status FROM builds b JOIN tasks t ON t.id = b.task_id WHERE "
        + " AND ".join(conditions) + " ORDER BY b.seq", parameters,
    )
    for row in rows:
        payload = bytes(row["package"])
        if digest(payload) != package_sha256:
            require(build_id is None, "PACKAGE_HASH_MISMATCH")
            continue
        report = json.loads(row["report_json"])
        spec = json.loads(row["spec_json"])
        require(build_id is None or row["status"] == "built", "BUILD_NOT_AVAILABLE")
        require(report.get("ok") is True and report.get("status") == "built"
                and report.get("deliverable") is False
                and report.get("artifact", {}).get("sha256") == package_sha256
                and report.get("specSha256") == row["spec_sha256"] == digest(encoded(spec))
                and report.get("specVersion") == row["spec_version"] == spec.get("version")
                and report.get("taskId") == row["id"]
                and spec.get("projectId") == row["project_id"], "BUILD_BINDING_MISMATCH")
        require(match is None, "ARTIFACT_HASH_AMBIGUOUS")
        record = {
            "packageSha256": package_sha256,
            "sizeBytes": len(payload),
            "status": "built",
            "deliverable": False,
            "taskId": row["id"],
            "projectId": row["project_id"],
            "confirmationEventId": report.get("confirmationEventId"),
            "specVersion": row["spec_version"],
            "specSha256": row["spec_sha256"],
            "templateVersion": report.get("templateVersion"),
            "model": report.get("model"),
            "sourceSha256": report.get("sourceSha256"),
            "sourceRevision": report.get("sourceRevision", []),
            "checks": report.get("checks", []),
            "isolatedChecks": report.get("isolatedChecks", {}),
            "modelAccounting": report.get("modelAccounting", {"spentMicros": 0, "reservedMicros": 0, "calls": []}),
            "buildId": row["seq"],
            "report": report,
        }
        match = record, payload, spec
    require(match is not None, "ARTIFACT_NOT_FOUND")
    return match


def artifact_record(store: TaskStore, package_sha256: str, *, task_id: str | None = None) -> dict[str, Any]:
    with store._transaction() as db:
        record, _, _ = _artifact_snapshot(db, package_sha256, task_id=task_id)
        return record


def _write_artifact(output: Path, payload: bytes) -> Path:
    output = Path(os.path.abspath(output))
    no_links(output.parent)
    require(output.parent.is_dir(), "DELIVERY_NOT_FOUND")
    require(not output.exists(), "DELIVERY_DESTINATION_EXISTS")
    temporary = output.with_name("." + output.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(payload)
        try:
            if os.name == "nt":
                temporary.rename(output)
            else:
                os.link(temporary, output)
        except FileExistsError:
            raise DeliveryError("DELIVERY_DESTINATION_EXISTS") from None
    finally:
        temporary.unlink(missing_ok=True)
    return output


def export_artifact(store: TaskStore, package_sha256: str, output: Path) -> dict[str, Any]:
    with store._transaction() as db:
        record, payload, _ = _artifact_snapshot(db, package_sha256)
    path = _write_artifact(output, payload)
    return {"path": str(path), "packageSha256": package_sha256, "sizeBytes": len(payload),
            "status": "built", "deliverable": False, "taskId": record["taskId"]}


def _publication_fields(db: sqlite3.Connection, request: dict) -> dict:
    try:
        record, payload, spec = _artifact_snapshot(db, request["packageSha256"], build_id=request["buildId"])
        require(all(request[key] == record[key] for key in delivery_protocol.BUILD | {"projectId"}),
                "DELIVERY_BINDING_MISMATCH")
        report = record["report"]
        binding = db.execute(
            "SELECT confirmation_event_id, project_id, spec_version, spec_sha256 FROM confirmation_tasks"
            " WHERE task_id = ?", (record["taskId"],)
        ).fetchone()
        require(spec["status"] == "confirmed" and report.get("projectId") == record["projectId"] and (
            tuple(binding) == (record["confirmationEventId"], record["projectId"],
                               record["specVersion"], record["specSha256"])
            if binding else record["confirmationEventId"] is None
        ), "DELIVERY_BINDING_MISMATCH")
        manifest, manifest_hash = _checked_package(payload, report, spec)
        require(report.get("stage") == "complete" and report.get("staticChecks") == record["checks"]
                and report["artifact"].get("sizeBytes") == len(payload), "BUILD_NOT_AVAILABLE")
        packaging = report["packaging"]
        require(packaging.get("ok") is True and packaging.get("deterministic") is True
                and packaging.get("roundTrip") == "passed" and packaging.get("sizeBytes") == len(payload)
                and packaging.get("packageSha256") == request["packageSha256"]
                and packaging.get("sourceSha256") == record["sourceSha256"], "BUILD_NOT_AVAILABLE")
        isolated = record["isolatedChecks"]
        require(set(isolated) == {"build", "test", "preview"}
                and all(result["code"] == "OK" and type(result["exitCode"]) is int and result["exitCode"] == 0
                        for result in isolated.values())
                and report.get("executedGeneratedCode") is True
                and INTERACTION_PASS in isolated["preview"]["output"], "BUILD_NOT_AVAILABLE")
    except DeliveryError as error:
        if error.code in {"BUILD_BINDING_MISMATCH", "PACKAGE_HASH_MISMATCH", "DELIVERY_BINDING_MISMATCH"}:
            raise DeliveryError("DELIVERY_BINDING_MISMATCH") from None
        raise DeliveryError("BUILD_NOT_AVAILABLE") from None
    except (ValueError, AttributeError, KeyError, TypeError, zipfile.BadZipFile):
        raise DeliveryError("BUILD_NOT_AVAILABLE") from None
    return {
        "specVersion": record["specVersion"], "specSha256": record["specSha256"],
        "pluginId": manifest["id"], "pluginName": manifest["name"], "pluginVersion": manifest["version"],
        "hostApi": manifest["hostApi"], "manifestSha256": manifest_hash, "sizeBytes": len(payload),
        "packageFile": f"{manifest['id']}-{manifest['version']}.zip",
        "checks": dict.fromkeys(delivery_protocol.CHECKS, True),
    }


def _utc(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def publish_candidate(
    store: TaskStore, request: dict, pairing_expiry: Callable[[dict, datetime], datetime],
    *, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> dict:
    """Persist the request and receipt with the snapshot reference in one transaction."""
    request_json = encoded(request).decode("utf-8")
    request = delivery_protocol.parse(request_json)
    require(request["type"] == "delivery.publish", "INVALID_REQUEST")
    request_id = request["requestId"]
    with store._transaction() as db:
        prior = db.execute("SELECT request_json, receipt_json FROM candidate_deliveries WHERE request_id = ?",
                           (request_id,)).fetchone()
        if prior is not None:
            require(prior["request_json"] == request_json, "REQUEST_ID_CONFLICT")
            receipt = delivery_protocol.parse(prior["receipt_json"])
        else:
            fields = _publication_fields(db, request)
            offered_at = clock()
            expires_at = min(pairing_expiry(request, offered_at), offered_at + delivery_protocol.MAX_OFFER_AGE)
            require(expires_at > offered_at, "AUTH_REQUIRED")
            receipt = {
                "deliveryVersion": 1, "type": "delivery.receipt", "deliveryId": str(uuid.uuid4()),
                **{key: request[key] for key in delivery_protocol.TARGET | delivery_protocol.BUILD},
                **fields, "offeredAt": _utc(offered_at), "expiresAt": _utc(expires_at),
            }
            receipt_json = encoded(receipt).decode("utf-8")
            try:
                delivery_protocol.parse(receipt_json)
            except ProtocolError:
                raise DeliveryError("BUILD_NOT_AVAILABLE") from None
            db.execute(
                "INSERT INTO candidate_deliveries(id, request_id, request_json, build_id, receipt_json, status, state_at)"
                " VALUES (?, ?, ?, ?, ?, 'offered', ?)",
                (receipt["deliveryId"], request_id, request_json, request["buildId"], receipt_json, receipt["offeredAt"]),
            )
    return {"deliveryVersion": 1, "type": "delivery.published", "requestId": request_id, "receipt": receipt}


def _offer_row(db: sqlite3.Connection, delivery_id: str) -> sqlite3.Row:
    require(UUID.fullmatch(delivery_id), "INVALID_REQUEST")
    row = db.execute("SELECT * FROM candidate_deliveries WHERE id = ?", (delivery_id,)).fetchone()
    require(row is not None, "DELIVERY_NOT_FOUND")
    return row


def _offer_state(db: sqlite3.Connection, row: sqlite3.Row, receipt: dict, now: datetime) -> tuple[str, str]:
    status, state_at = row["status"], row["state_at"]
    if status == "offered" and now >= datetime.fromisoformat(receipt["expiresAt"]):
        status, state_at = "expired", receipt["expiresAt"]
        db.execute("UPDATE candidate_deliveries SET status = ?, state_at = ? WHERE id = ?",
                   (status, state_at, row["id"]))
    return status, state_at


def inspect_candidate(store: TaskStore, delivery_id: str, *, now: datetime) -> dict:
    """Read local publication history, including expired offers."""
    with store._transaction() as db:
        row = _offer_row(db, delivery_id)
        receipt = delivery_protocol.parse(row["receipt_json"])
        state, state_at = _offer_state(db, row, receipt, now)
        return {"status": state, "stateAt": state_at, "receipt": receipt}


def list_candidates(store: TaskStore, request: dict, scope: delivery_protocol.Scope,
                    *, clock: Callable[[], datetime]) -> dict:
    with store._transaction() as db:
        now = clock()
        rows = db.execute("""SELECT receipt_json FROM candidate_deliveries
            WHERE status = 'offered' AND id > ?
              AND json_extract(receipt_json, '$.sourceFingerprint') = ?
              AND json_extract(receipt_json, '$.deviceId') = ?
              AND json_extract(receipt_json, '$.credentialId') = ?
              AND json_extract(receipt_json, '$.projectId') = ?
              AND json_extract(receipt_json, '$.expiresAt') >= ?
            ORDER BY id""", (request["after"], scope.source_fingerprint, scope.device_id, scope.credential_id,
                             scope.project_id, now.strftime("%Y-%m-%dT%H:%M:%S")))
        # The SQL cutoff includes the entire current UTC second. Compare the exact instant below.
        receipts = (delivery_protocol.parse(row["receipt_json"]) for row in rows)
        active = (receipt for receipt in receipts if now < datetime.fromisoformat(receipt["expiresAt"]))
        limit = request["limit"]
        page = list(islice(active, limit + 1))
    return {"deliveryVersion": 1, "type": "delivery.page", "requestId": request["requestId"],
            "projectId": scope.project_id, "after": request["after"], "receipts": page[:limit],
            "hasMore": len(page) > limit}


def _bound_payload(db: sqlite3.Connection, row: sqlite3.Row, receipt: dict) -> bytes:
    record, payload, _ = _artifact_snapshot(db, receipt["packageSha256"], build_id=row["build_id"])
    require(receipt["deliveryId"] == row["id"] and all(
        receipt[key] == record[key] for key in
        delivery_protocol.BUILD | {"projectId", "specVersion", "specSha256", "sizeBytes"}
    ), "DELIVERY_BINDING_MISMATCH")
    return payload


def read_candidate(store: TaskStore, request: dict, scope: delivery_protocol.Scope,
                   *, clock: Callable[[], datetime]) -> tuple[dict, bytes | None]:
    with store._transaction() as db:
        now = clock()
        row = _offer_row(db, request["deliveryId"])
        receipt = delivery_protocol.parse(row["receipt_json"])
        receipt_scope = delivery_protocol.Scope(receipt["sourceFingerprint"], receipt["deviceId"],
                                                receipt["credentialId"], receipt["projectId"])
        require(receipt["deliveryId"] == row["id"] and receipt_scope == scope, "DELIVERY_NOT_FOUND")
        status, _ = _offer_state(db, row, receipt, now)
        if status == "offered":
            if request["type"] == "delivery.lookup":
                return receipt, None
            delivery_protocol.check_segment(request, receipt)
            try:
                payload = _bound_payload(db, row, receipt)
            except DeliveryError:
                raise DeliveryError("DELIVERY_BINDING_MISMATCH") from None
            offset = request["offset"]
            return receipt, payload[offset:offset + request["length"]]
    raise DeliveryError("DELIVERY_EXPIRED" if status == "expired" else "DELIVERY_REVOKED")


def revoke_candidate(store: TaskStore, request: dict, *, clock: Callable[[], datetime]) -> dict:
    delivery_protocol.validate(request)
    require(request["type"] == "delivery.revoke", "INVALID_REQUEST")
    delivery_id, request_id = request["deliveryId"], request["requestId"]
    with store._transaction() as db:
        prior = db.execute("SELECT delivery_id FROM candidate_revocations WHERE request_id = ?",
                           (request_id,)).fetchone()
        if prior is not None:
            require(prior["delivery_id"] == delivery_id, "REQUEST_ID_CONFLICT")
            status = "revoked"
        else:
            row = _offer_row(db, delivery_id)
            receipt = delivery_protocol.parse(row["receipt_json"])
            now = clock()
            status, _ = _offer_state(db, row, receipt, now)
            if status == "offered":
                db.execute("UPDATE candidate_deliveries SET status = 'revoked', state_at = ? WHERE id = ?",
                           (_utc(now), delivery_id))
            if status != "expired":
                db.execute("INSERT INTO candidate_revocations(request_id, delivery_id) VALUES (?, ?)",
                           (request_id, delivery_id))
    require(status != "expired", "DELIVERY_EXPIRED")
    return {"deliveryVersion": 1, "type": "delivery.revoked", "requestId": request_id, "deliveryId": delivery_id}


def export_candidate(store: TaskStore, delivery_id: str, output: Path) -> dict:
    """Export the exact original ZIP referenced by a local publication record."""
    with store._transaction() as db:
        row = _offer_row(db, delivery_id)
        receipt = delivery_protocol.parse(row["receipt_json"])
        payload = _bound_payload(db, row, receipt)
    path = _write_artifact(output, payload)
    return {"path": str(path), "deliveryId": delivery_id, "packageSha256": receipt["packageSha256"],
            "sizeBytes": len(payload), "status": "built", "deliverable": False}


class AdbTransport:
    """Opt-in, explicitly selected ADB transport with bounded commands."""
    def __init__(self, executable: str, serial: str, *, allow_physical: bool = False) -> None:
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", serial), "INVALID_DEVICE_SERIAL")
        self.executable, self.serial = executable, serial
        devices = self.run("devices", selected=False)
        selected = [line.split() for line in devices.splitlines() if line.split()[:1] == [serial]]
        require(len(selected) == 1 and selected[0][1:] == ["device"], "DEVICE_NOT_READY")
        emulator = self.run("shell", "getprop", "ro.kernel.qemu").strip() == "1"
        require(emulator or allow_physical, "PHYSICAL_DEVICE_REQUIRES_OPT_IN")

    def run(self, *args: str, selected: bool = True) -> str:
        command = [self.executable, *(["-s", self.serial] if selected else []), *args]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise DeliveryError("ADB_UNAVAILABLE_OR_TIMEOUT") from None
        require(result.returncode == 0, "ADB_COMMAND_FAILED")
        return result.stdout

    def remote_hash(self, path: str) -> str:
        result = self.run("shell", "toybox", "sha256sum", path).split()
        require(len(result) >= 2 and re.fullmatch(r"[0-9a-f]{64}", result[0]), "DEVICE_HASH_UNAVAILABLE")
        return result[0]


def push_delivery(store: TaskStore, task_id: str, directory: Path, transport: AdbTransport) -> dict[str, Any]:
    receipt = verify_delivery(store, task_id, directory)
    # Never use a name/path supplied by a copied receipt or arbitrary shell input.
    remote = f"/sdcard/Download/stage31-{receipt['taskId']}.zip"
    temporary = remote + ".part-" + uuid.uuid4().hex
    try:
        transport.run("push", str(Path(directory).absolute() / receipt["packageFile"]), temporary)
        require(transport.remote_hash(temporary) == receipt["packageSha256"], "DEVICE_HASH_MISMATCH")
        # Android shared storage does not support hardlinks. Toybox mv -n keeps
        # existing files intact; the following hash check detects a conflict.
        transport.run("shell", "mv", "-n", temporary, remote)
        require(transport.remote_hash(remote) == receipt["packageSha256"], "DEVICE_HASH_MISMATCH")
    finally:
        transport.run("shell", "rm", "-f", temporary)
    return {"ok": True, "status": "transferred", "deviceSerial": transport.serial,
            "remotePath": remote, "packageSha256": receipt["packageSha256"],
            "pluginId": receipt["pluginId"], "pluginVersion": receipt["pluginVersion"],
            "imported": False, "deliverable": False}


def main() -> int:
    parser = argparse.ArgumentParser(description="Export, verify and explicitly transfer a local development package.")
    parser.add_argument("--store", type=Path, default=DEFAULT_STORE)
    commands = parser.add_subparsers(dest="command", required=True)
    lookup = commands.add_parser("lookup", help="Resolve a successful immutable build by package SHA-256")
    lookup.add_argument("package_sha256")
    lookup.add_argument("--task-id", help="Select a known task when multiple builds share the same ZIP digest")
    export_hash = commands.add_parser("export-sha", help="Export exact bytes from a retained build hash")
    export_hash.add_argument("package_sha256")
    export_hash.add_argument("--output", type=Path, required=True)
    export_offer = commands.add_parser("export-candidate", help="Export exact bytes referenced by a local delivery ID")
    export_offer.add_argument("delivery_id")
    export_offer.add_argument("--output", type=Path, required=True)
    for name in ("export", "verify", "push"):
        sub = commands.add_parser(name)
        sub.add_argument("task_id")
        sub.add_argument("--directory", type=Path, required=True)
        if name == "push":
            sub.add_argument("--serial", required=True, help="Explicit serial from adb devices; never chooses a default device")
            sub.add_argument("--adb", default=str(Path(os.environ.get("LOCALAPPDATA", "")) / "Android/Sdk/platform-tools/adb.exe") if os.name == "nt" else "adb")
            sub.add_argument("--allow-physical", action="store_true", help="Explicitly permit physical-device transfer")
    args = parser.parse_args()
    try:
        store = TaskStore(args.store)
        if args.command == "lookup":
            result = {"ok": True, **artifact_record(store, args.package_sha256, task_id=args.task_id)}
        elif args.command == "export-sha":
            result = {"ok": True, **export_artifact(store, args.package_sha256, args.output)}
        elif args.command == "export-candidate":
            result = {"ok": True, **export_candidate(store, args.delivery_id, args.output)}
        elif args.command == "export":
            result = {"ok": True, "status": "exported", **export_delivery(store, args.task_id, args.directory)}
        elif args.command == "verify":
            result = {"ok": True, "status": "verified", **verify_delivery(store, args.task_id, args.directory)}
        else:
            verify_delivery(store, args.task_id, args.directory)
            transport = AdbTransport(args.adb, args.serial, allow_physical=args.allow_physical)
            result = push_delivery(store, args.task_id, args.directory, transport)
    except (DeliveryError, TaskError, PackageError, GenerationError, ProtocolError) as error:
        result = {"ok": False, "code": error.code, "deliverable": False}
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile):
        result = {"ok": False, "code": "DELIVERY_INVALID_OR_UNAVAILABLE", "deliverable": False}
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
