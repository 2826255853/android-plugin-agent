"""Start the local HTTPS receiver and operate it from its desktop console."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import secrets
import select
import socket
import socketserver
import sqlite3
import ssl
import subprocess
import sys
import threading
from collections import deque
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

import delivery_protocol
import account_plugin_sync as plugin_sync
from message_protocol import (
    CREDENTIAL, DEVICE_ID, MAX_REQUEST_BYTES, RETRY_WINDOW_SECONDS, SCHEMA_VERSION,
    UUID, ProtocolError, parse_json, validate_envelope,
)
from dialogue_coordinator import DEFAULT_MODEL_CONFIG, DialogueCoordinator
from workflows.draft import DEFAULT_DRAFT_WORKFLOW, DRAFT_WORKFLOWS, DraftWorkflowError
from workflows.patch import DEFAULT_GENERATION_WORKFLOW, PRODUCTION_WORKFLOWS, PatchWorkflow, PatchWorkflowError
from workflows.dialogue_graph import (DEFAULT_DIALOGUE_WORKFLOW, DIALOGUE_WORKFLOWS,
                                      DialogueGraphError)
from automatic_generation import AutomaticGeneration
from dialogue_protocol import strict_object, validate as validate_dialogue
from model_boundary import MAX_PROJECT_BUDGET, MODELS, Config, ModelError, MockProvider
from openai_model import OpenAIProvider
from plugin_delivery import (DeliveryError, inspect_candidate, list_candidates, publish_candidate,
                             read_candidate, revoke_candidate)
from receiver_inbox import Inbox
from task_runtime import CODE, DEFAULT_STORE as DEFAULT_TASK_STORE, TaskError, TaskStore
from receiver_storage import ReceiverStorage, StorageError
from relay_model import RelayProvider
from spec_workflow import SPEC_DIRECTORY


PAIRING_DURATION = timedelta(minutes=10)
DEVICE_LIFETIME = timedelta(days=90)
PAIRING_RATE_WINDOW = 60
PAIRING_ATTEMPTS = 10
PASSWORD_ITERATIONS = 310_000
MAX_PENDING = 8
MAX_CONNECTIONS = 16
IO_TIMEOUT = 5
REQUEST_TIMEOUT = 10
ROUTES = {"/v1/pair": "pair.request", "/v1/messages": "message.send", "/v1/status": "status.query"}
DIALOGUE_ROUTES = {
    "/v1/dialogue/pull": "dialogue.pull",
    "/v1/dialogue/ack": "dialogue.ack",
    "/v1/dialogue/submit": "phone.",
}
DELIVERY_ROUTES = {f"/v1/delivery/{action}": f"delivery.{action}" for action in ("query", "lookup", "download")}
WORKSHOP_STATUS_PATH = "/v1/workshop/status"
HOST_UPDATE_PATH = "/v1/host-update"
HOST_UPDATE_SEGMENT = 512 * 1024
MAX_HOST_APK = 64 * 1024 * 1024
DELIVERY_HTTP_ERRORS = {
    "DELIVERY_NOT_FOUND": 404, "REQUEST_ID_CONFLICT": 409, "DELIVERY_BINDING_MISMATCH": 409,
    "DELIVERY_EXPIRED": 410, "DELIVERY_REVOKED": 410, "DELIVERY_RANGE_INVALID": 416, "INTERNAL_ERROR": 500,
}
HTTP_ERRORS = {
    "AUTH_REQUIRED": 401, "DEVICE_REVOKED": 403, "PAIRING_REQUIRED": 403,
    "PAIRING_EXPIRED": 410, "MESSAGE_NOT_FOUND": 404, "MESSAGE_ID_CONFLICT": 409,
    "MESSAGE_SEQUENCE_CONFLICT": 409, "PAYLOAD_TOO_LARGE": 413,
    "PAIRING_RATE_LIMITED": 429, "RATE_LIMITED": 429, "INTERNAL_ERROR": 503,
    "ACCOUNT_EXISTS": 409, "ACCOUNT_NOT_FOUND": 401, "ACCOUNT_INVALID": 401,
    "UNSUPPORTED_SCHEMA_VERSION": 400, "SESSION_NOT_FOUND": 404, "CURSOR_EXPIRED": 409,
    "INVALID_CURSOR": 409, "EVENT_ID_CONFLICT": 409, "EVENT_SEQUENCE_CONFLICT": 409,
    "STALE_EVENT": 409, "EXPIRED_EVENT": 409, "SPEC_MISMATCH": 409, "INVALID_STATE": 409,
}
PLUGIN_SYNC_HTTP_ERRORS = {"PLUGIN_SYNC_CONFLICT": 409, "PLUGIN_SYNC_LIMIT": 409, "PLUGIN_SYNC_PACKAGE_INVALID": 422}


def now() -> datetime:
    return datetime.now(timezone.utc)


def timestamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def date(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def envelope(operation: str, **fields) -> dict:
    return {"schemaVersion": SCHEMA_VERSION, "requestId": str(uuid4()),
            "createdAt": timestamp(now()), "operation": operation, **fields}


def response(operation: str, request_id: str | None, **fields) -> dict:
    return validate_envelope(envelope(operation, inReplyTo=request_id or str(uuid4()), **fields))


def audit(message_id: str | None, **event: str) -> None:
    if message_id is not None:
        event["messageId"] = message_id
    print(json.dumps({"at": timestamp(now()), **event}), file=sys.stderr, flush=True)


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def lan_address(value: str) -> str:
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError as exc:
        raise argparse.ArgumentTypeError("select a specific local IPv4 address") from exc
    networks = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16")
    if address == ipaddress.IPv4Address("127.0.0.1") or any(
        address in ipaddress.IPv4Network(network) for network in networks
    ):
        return str(address)
    raise argparse.ArgumentTypeError("select a private/link-local LAN address or 127.0.0.1 for local testing")


@dataclass
class PendingPair:
    request_id: str
    device_id: str
    name: str
    client_fingerprint: str
    expires_at: datetime
    decided: threading.Event = field(default_factory=threading.Event)
    approved: bool = False

    def details(self) -> dict:
        return {"requestId": self.request_id, "deviceId": self.device_id, "deviceName": self.name,
                "clientKeyFingerprint": self.client_fingerprint, "expiresAt": timestamp(self.expires_at)}


class Receiver:
    def __init__(self, storage: ReceiverStorage, fingerprint: str, inbox: Inbox,
                 *, spec_store: Path = SPEC_DIRECTORY / "projects", model_config=DEFAULT_MODEL_CONFIG, provider=None, providers=None,
                 task_store: TaskStore | None = None, task_max_cost_micros: int = 1_000_000,
                 draft_workflow=DEFAULT_DRAFT_WORKFLOW, dialogue_workflow=DEFAULT_DIALOGUE_WORKFLOW,
                 production_orchestration="legacy"):
        self.storage = storage
        self.fingerprint = fingerprint
        self.message_store = inbox
        self.database = inbox.database
        self.task_store = task_store
        self.automatic_generation = None
        self.dialogue = DialogueCoordinator(inbox, provider, providers=providers, config=model_config, spec_store=spec_store,
                                            task_store=task_store,
                                            task_max_cost_micros=task_max_cost_micros, draft_workflow=draft_workflow,
                                            dialogue_workflow=dialogue_workflow,
                                            production_orchestration=production_orchestration,
                                            checkpoint_path=storage.root / "dialogue-checkpoints.sqlite3")
        self.devices = storage.load_devices()
        self.lock = threading.Lock()
        self.code: tuple[str, datetime] | None = None
        self.attempts: deque[float] = deque()
        self.pending: dict[str, PendingPair] = {}
        self.stopped = False
        with self.database:
            self.database.execute("""CREATE TABLE IF NOT EXISTS local_account (
                id INTEGER PRIMARY KEY CHECK (id = 1), username TEXT NOT NULL UNIQUE,
                salt BLOB NOT NULL, password_hash BLOB NOT NULL, iterations INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )""")
        self.plugin_sync = plugin_sync.AccountPluginSync(self.database)

    def authenticate_account(self, request: dict) -> dict:
        username = request["username"].lower()
        password = request["password"]
        action = request["accountAction"]
        with self.lock, self.message_store.database_lock:
            row = self.database.execute("SELECT username, salt, password_hash, iterations FROM local_account WHERE id = 1").fetchone()
            if action == "register":
                if row is not None:
                    raise ProtocolError("ACCOUNT_EXISTS")
                salt = secrets.token_bytes(16)
                digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS)
                try:
                    with self.database:
                        self.database.execute(
                            "INSERT INTO local_account (id, username, salt, password_hash, iterations, created_at) VALUES (1, ?, ?, ?, ?, ?)",
                            (username, salt, digest, PASSWORD_ITERATIONS, timestamp(now())),
                        )
                except sqlite3.IntegrityError as error:
                    raise ProtocolError("ACCOUNT_EXISTS") from error
            else:
                if row is None:
                    raise ProtocolError("ACCOUNT_NOT_FOUND")
                digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), row["salt"], row["iterations"])
                if row["username"] != username or not secrets.compare_digest(row["password_hash"], digest):
                    raise ProtocolError("ACCOUNT_INVALID")
            credential_id = str(uuid4())
            credential = secrets.token_urlsafe(32)
            expiry = timestamp(now() + DEVICE_LIFETIME)
            updated = self.revoked_devices(request["deviceId"])
            updated[credential_id] = {
                "deviceId": request["deviceId"], "deviceName": request["deviceName"],
                "clientKeyFingerprint": request["clientKeyFingerprint"],
                "credentialDigest": token_digest(credential), "credentialExpiresAt": expiry,
                "accountUsername": username,
            }
            self.storage.save_devices(updated)
            self.devices = updated
            return response("pair.confirm", request["requestId"], approved=True, deviceId=request["deviceId"],
                            credential=credential, credentialId=credential_id, credentialExpiresAt=expiry,
                            serverCertificateFingerprint=self.fingerprint)

    def open_pairing(self) -> dict:
        with self.lock:
            code = f"{secrets.randbelow(1_000_000):06d}"
            expires_at = now() + PAIRING_DURATION
            self.code = code, expires_at
            return {"pairingCode": code, "expiresAt": timestamp(expires_at),
                    "serverCertificateFingerprint": self.fingerprint}

    def active_pairing_code(self) -> tuple[str, datetime] | None:
        with self.lock:
            return self.code if self.code and self.code[1] > now() else None

    def count_pairing_attempt(self) -> None:
        with self.lock:
            cutoff = monotonic() - PAIRING_RATE_WINDOW
            while self.attempts and self.attempts[0] <= cutoff:
                self.attempts.popleft()
            if len(self.attempts) >= PAIRING_ATTEMPTS:
                raise ProtocolError("PAIRING_RATE_LIMITED")
            self.attempts.append(monotonic())

    def begin_pairing(self, request: dict) -> PendingPair:
        with self.lock:
            current = now()
            expires_at = date(request["expiresAt"])
            if expires_at <= current or (self.code and self.code[1] <= current):
                raise ProtocolError("PAIRING_EXPIRED")
            if self.code is None or not secrets.compare_digest(self.code[0], request["pairingCode"]):
                raise ProtocolError("PAIRING_REQUIRED")
            request_id = request["requestId"]
            if request_id in self.pending:
                raise ProtocolError("INVALID_REQUEST")
            if len(self.pending) >= MAX_PENDING:
                raise ProtocolError("PAIRING_RATE_LIMITED")
            pending = PendingPair(request_id, request["deviceId"], request["deviceName"],
                                  request["clientKeyFingerprint"], min(expires_at, self.code[1]))
            self.code = None
            self.pending[request_id] = pending
            return pending

    def decide(self, request_id: str, approved: bool) -> None:
        with self.lock:
            pending = self.pending.get(request_id)
            if pending is None or pending.decided.is_set() or pending.expires_at <= now():
                raise ProtocolError("PAIRING_EXPIRED")
            pending.approved = approved
            pending.decided.set()

    def finish_pairing(self, pending: PendingPair) -> dict:
        with self.lock:
            if self.stopped:
                raise ProtocolError("INTERNAL_ERROR")
            fields = {"deviceId": pending.device_id}
            if pending.expires_at <= now():
                return response("pair.confirm", pending.request_id, approved=False,
                                errorCode="PAIRING_EXPIRED", **fields)
            if not pending.approved:
                return response("pair.confirm", pending.request_id, approved=False,
                                errorCode="PAIRING_REJECTED", **fields)
            credential_id = str(uuid4())
            credential = secrets.token_urlsafe(32)
            expiry = timestamp(now() + DEVICE_LIFETIME)
            updated = self.revoked_devices(pending.device_id)
            updated[credential_id] = {
                **fields, "deviceName": pending.name, "clientKeyFingerprint": pending.client_fingerprint,
                "credentialDigest": token_digest(credential), "credentialExpiresAt": expiry,
            }
            self.storage.save_devices(updated)
            self.devices = updated
            return response("pair.confirm", pending.request_id, approved=True, credential=credential,
                            credentialId=credential_id, credentialExpiresAt=expiry,
                            serverCertificateFingerprint=self.fingerprint, **fields)

    def wait_for_pairing(self, request: dict, connection: ssl.SSLSocket) -> dict:
        pending = self.begin_pairing(request)
        try:
            while pending.expires_at > now():
                if pending.decided.wait(min(0.5, max(0, (pending.expires_at - now()).total_seconds()))):
                    break
                # One HTTP request per TLS connection. Incoming data or EOF abandons this wait.
                if connection.pending() or select.select([connection], [], [], 0)[0]:
                    raise ConnectionAbortedError()
            return self.finish_pairing(pending)
        finally:
            with self.lock:
                del self.pending[pending.request_id]

    def revoked_devices(self, device_id: str) -> dict:
        revoked_at = timestamp(now())
        return {
            credential_id: {**record, "revokedAt": revoked_at}
            if record["deviceId"] == device_id and "revokedAt" not in record else record
            for credential_id, record in self.devices.items()
        }

    def revoke(self, device_id: str, reason: str) -> None:
        with self.lock:
            if not DEVICE_ID.fullmatch(device_id):
                raise ProtocolError("INVALID_REQUEST")
            active = next((key for key, record in self.devices.items()
                          if record["deviceId"] == device_id and "revokedAt" not in record), None)
            if active is None:
                raise ProtocolError("PAIRING_REQUIRED")
            request = validate_envelope(envelope("pair.revoke", deviceId=device_id, credentialId=active, reason=reason))
            updated = self.revoked_devices(request["deviceId"])
            self.storage.save_devices(updated)
            self.devices = updated

    def message(self, request: dict, token: str) -> tuple[int, dict]:
        with self.lock:
            device_id, credential_id = request["deviceId"], request["credentialId"]
            message_id = request["messageId"]
            record = self.devices.get(credential_id)
            if (record is None or record["deviceId"] != device_id
                    or not secrets.compare_digest(record["credentialDigest"], token_digest(token))):
                raise ProtocolError("AUTH_REQUIRED")
            if "revokedAt" in record:
                audit(message_id, error="DEVICE_REVOKED")
                return 403, response("pair.revoked", request["requestId"], deviceId=device_id,
                                     credentialId=credential_id, revokedAt=record["revokedAt"])
            if date(record["credentialExpiresAt"]) <= now():
                raise ProtocolError("PAIRING_EXPIRED")
            if self.stopped:
                raise ProtocolError("INTERNAL_ERROR")
            if request["operation"] == "message.send":
                received_at = now()
                retry_cutoff = received_at - timedelta(seconds=RETRY_WINDOW_SECONDS)
                if date(request["createdAt"]) < retry_cutoff:
                    raise ProtocolError("RETRY_WINDOW_EXPIRED")
                message, inserted = self.message_store.save(request, timestamp(received_at), retry_cutoff)
                self.dialogue.ingest(message)
                audit(message_id, status=message["status"] if inserted else "duplicate")
                return 200, response(
                    "message.receipt", request["requestId"], requestId=message["receipt_id"],
                    createdAt=message["received_at"], receivedAt=message["received_at"],
                    deviceId=device_id, messageId=message_id, projectId=message["project_id"],
                    sequence=message["sequence"], status=message["status"], retryable=False,
                )
            message = self.message_store.get(device_id, message_id)
            if message is None:
                raise ProtocolError("MESSAGE_NOT_FOUND")
            return 200, response(
                "status.response", request["requestId"], deviceId=device_id, messageId=message_id,
                projectId=message["project_id"], sequence=message["sequence"],
                status=message["status"], updatedAt=message["received_at"], retryable=False,
            )

    def dialogue_request(self, request: dict, token: str, credential_id: str) -> tuple[dict, dict[str, str]]:
        with self.lock:
            device_id = request["deviceId"]
            record = self.devices.get(credential_id)
            if (record is None or record["deviceId"] != device_id
                    or not secrets.compare_digest(record["credentialDigest"], token_digest(token))):
                raise ProtocolError("AUTH_REQUIRED")
            if "revokedAt" in record:
                raise ProtocolError("DEVICE_REVOKED")
            if date(record["credentialExpiresAt"]) <= now():
                raise ProtocolError("AUTH_REQUIRED")
            if self.stopped:
                raise ProtocolError("INTERNAL_ERROR")

            kind = request["type"]
            if kind == "dialogue.pull":
                page = self.dialogue.pull(request)
                headers = {}
                if not page["hasMore"]:
                    try:
                        task_status = self.dialogue.task_status(request)
                    except (OSError, sqlite3.Error, TaskError):
                        task_status = None
                    if task_status is not None:
                        headers["X-Dialogue-Task-Status"] = task_status["status"]
                        reason = task_status.get("reason")
                        if (task_status["status"] == "ready" and self.automatic_generation is not None
                                and self.automatic_generation.environment_unavailable):
                            reason = "ISOLATION_UNAVAILABLE"
                        for header, code in (("X-Dialogue-Task-Reason", reason),
                                             ("X-Dialogue-Build-Failure", task_status.get("buildFailure"))):
                            if isinstance(code, str) and CODE.fullmatch(code):
                                headers[header] = code
                        if task_status.get("canRetry"):
                            headers["X-Dialogue-Build-Retry"] = "true"
                return page, headers
            if kind == "dialogue.ack":
                return self.dialogue.acknowledge(request), {}
            return self.dialogue.submit(request, source_fingerprint=self.fingerprint, credential_id=credential_id), {}

    @staticmethod
    def dialogue_error(request: dict | None, code: str) -> dict:
        request = request or {}
        device_id = request.get("deviceId")
        project_id = request.get("projectId")
        session_id = request.get("sessionId")
        if not isinstance(device_id, str) or not DEVICE_ID.fullmatch(device_id):
            device_id = "unknown-device"
        if not isinstance(project_id, str) or not DEVICE_ID.fullmatch(project_id):
            project_id = "unknown-project"
        if not isinstance(session_id, str) or not UUID.fullmatch(session_id):
            session_id = str(uuid4())
        return {
            "dialogueVersion": 1, "deviceId": device_id, "projectId": project_id,
            "sessionId": session_id, "type": "dialogue.error", "code": code,
        }

    def list_pending(self) -> list[dict]:
        with self.lock:
            return [item.details() for item in self.pending.values()
                    if not item.decided.is_set() and item.expires_at > now()]

    def list_devices(self) -> list[dict]:
        with self.lock:
            latest = {item["deviceId"]: (key, item) for key, item in self.devices.items()}
            return [
                {**{key: record[key] for key in ("deviceId", "deviceName", "credentialExpiresAt")},
                 "credentialId": credential_id,
                 "status": "revoked" if "revokedAt" in record else
                 "expired" if date(record["credentialExpiresAt"]) <= now() else "paired"}
                for credential_id, record in latest.values()
            ]

    def _delivery_pairing_expiry(self, request: dict, offered_at: datetime) -> datetime:
        if request["sourceFingerprint"] != self.fingerprint:
            raise DeliveryError("DELIVERY_BINDING_MISMATCH")
        record = self.devices.get(request["credentialId"])
        if record is None or record["deviceId"] != request["deviceId"]:
            raise DeliveryError("AUTH_REQUIRED")
        if "revokedAt" in record:
            raise DeliveryError("DEVICE_REVOKED")
        expiry = date(record["credentialExpiresAt"])
        if expiry <= offered_at:
            raise DeliveryError("AUTH_REQUIRED")
        return expiry

    def publish_delivery(self, request: dict) -> dict:
        if self.task_store is None:
            raise DeliveryError("BUILD_NOT_AVAILABLE")
        with self.lock:
            # Pairing rotation and revocation use this same lock.
            return publish_candidate(self.task_store, request, self._delivery_pairing_expiry, clock=now)

    def show_delivery(self, delivery_id: str) -> dict:
        if self.task_store is None:
            raise DeliveryError("DELIVERY_NOT_FOUND")
        return inspect_candidate(self.task_store, delivery_id, now=now())

    def revoke_delivery(self, request: dict) -> dict:
        if self.task_store is None:
            raise DeliveryError("DELIVERY_NOT_FOUND")
        return revoke_candidate(self.task_store, request, clock=now)

    def _paired_credential(self, token: str, credential_id: str) -> dict:
        record = self.devices.get(credential_id)
        if record is None or not secrets.compare_digest(record["credentialDigest"], token_digest(token)):
            raise ProtocolError("AUTH_REQUIRED")
        if "revokedAt" in record:
            raise ProtocolError("DEVICE_REVOKED")
        if self.stopped:
            raise ProtocolError("INTERNAL_ERROR")
        return record

    def check_active_pairing(self, token: str, credential_id: str) -> None:
        with self.lock:
            record = self._paired_credential(token, credential_id)
            if date(record["credentialExpiresAt"]) <= now():
                raise ProtocolError("PAIRING_EXPIRED")

    def workshop_status(self, token: str, credential_id: str) -> dict:
        self.check_active_pairing(token, credential_id)
        generation = self.automatic_generation
        return {
            "dialogueReady": self.dialogue.worker.is_alive() and not self.dialogue.stopped.is_set(),
            "generationReady": generation is not None and generation.worker.is_alive()
            and not generation.stopped.is_set() and not generation.environment_unavailable,
        }

    def plugin_sync_account(self, token: str, credential_id: str) -> str:
        # Called while holding the receiver and database locks, including at commit.
        record = self._paired_credential(token, credential_id)
        if date(record["credentialExpiresAt"]) <= now():
            raise ProtocolError("PAIRING_EXPIRED")
        row = self.database.execute("SELECT username, salt FROM local_account WHERE id = 1").fetchone()
        if row is None or record.get("accountUsername") != row["username"]:
            raise ProtocolError("PAIRING_REQUIRED")
        return hashlib.sha256(b"account-plugin-sync-v1\0" + row["salt"]).hexdigest()

    def delivery_request(self, request: dict, token: str, credential_id: str) -> tuple[dict, bytes | None]:
        with self.lock:
            record = self._paired_credential(token, credential_id)
            if self.task_store is None:
                raise ProtocolError("INTERNAL_ERROR")

            expiry = date(record["credentialExpiresAt"])

            def active_at() -> datetime:
                checked_at = now()
                if expiry <= checked_at:
                    raise ProtocolError("AUTH_REQUIRED")
                return checked_at

            scope = delivery_protocol.Scope(self.fingerprint, record["deviceId"], credential_id, request["projectId"])
            if request["type"] == "delivery.query":
                return list_candidates(self.task_store, request, scope, clock=active_at), None
            receipt, segment = read_candidate(self.task_store, request, scope, clock=active_at)
            if segment is not None:
                return receipt, segment
            return {"deliveryVersion": 1, "type": "delivery.found", "requestId": request["requestId"],
                    "receipt": receipt}, None

    def inbox(self) -> list[dict]:
        with self.lock:
            return self.message_store.list()

    def clear_inbox(self) -> int:
        with self.lock:
            return self.message_store.clear()

    def stop(self) -> None:
        with self.lock:
            self.stopped = True
            self.code = None
            for pending in self.pending.values():
                pending.decided.set()

    def expire_pairing_code(self) -> None:
        with self.lock:
            if self.code and self.code[1] <= now():
                self.code = None


class HostUpdateError(ValueError):
    pass


@dataclass(frozen=True)
class HostUpdate:
    metadata: dict
    apk: bytes

    @classmethod
    def load(cls, path: Path) -> HostUpdate:
        sdk = Path(os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
                   or Path(os.environ["LOCALAPPDATA"]) / "Android" / "Sdk")
        tools = sorted((sdk / "build-tools").glob("*/aapt2.exe"), reverse=True)
        if not tools:
            raise HostUpdateError("找不到 Android SDK Build Tools 中的 aapt2.exe")
        with path.open("rb") as source:
            apk = source.read(MAX_HOST_APK + 1)
        if not 0 < len(apk) <= MAX_HOST_APK:
            raise HostUpdateError("宿主 APK 大小必须在 1 字节至 64 MiB 之间")
        with TemporaryDirectory(prefix="workshop-host-update-") as directory:
            snapshot = Path(directory) / "host.apk"
            snapshot.write_bytes(apk)
            result = subprocess.run([str(tools[0]), "dump", "badging", str(snapshot)],
                                    capture_output=True, timeout=30)
        identity = re.search(rb"(?m)^package: name='([A-Za-z0-9_.]+)' versionCode='([1-9][0-9]{0,9})' "
                             rb"versionName='((?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8}))'"
                             rb"(?![^\r\n]*\bsplit=)(?![^\r\n]*\bversionCodeMajor=)", result.stdout)
        if result.returncode != 0 or identity is None:
            raise HostUpdateError("请选择具有 X.Y.Z 版本号的完整 APK")
        package, code, version = (value.decode("ascii") for value in identity.groups())
        if int(code) > 2_100_000_000:
            raise HostUpdateError("APK versionCode 超出范围")
        return cls({"packageName": package, "versionName": version, "versionCode": int(code),
                    "sizeBytes": len(apk), "sha256": hashlib.sha256(apk).hexdigest()}, apk)


class ReceiverServer(socketserver.ThreadingMixIn, HTTPServer):
    allow_reuse_address = False
    request_queue_size = MAX_CONNECTIONS

    def __init__(self, address: tuple[str, int], context: ssl.SSLContext, receiver: Receiver,
                 host_update: HostUpdate | None = None):
        self.context = context
        self.receiver = receiver
        self.host_update = host_update
        self.connections: set[ssl.SSLSocket] = set()
        self.connections_lock = threading.Lock()
        super().__init__(address, ReceiverHandler)

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        socketserver.TCPServer.server_bind(self)

    def service_actions(self) -> None:
        self.receiver.expire_pairing_code()

    def process_request(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        with self.connections_lock:
            if len(self.connections) >= MAX_CONNECTIONS:
                request.close()
                return
            request.settimeout(IO_TIMEOUT)
            connection = self.context.wrap_socket(request, server_side=True, do_handshake_on_connect=False)
            self.connections.add(connection)
        try:
            super().process_request(connection, client_address)
        except Exception:
            self.shutdown_request(connection)
            raise

    def finish_request(self, request: ssl.SSLSocket, client_address: tuple[str, int]) -> None:
        try:
            request.do_handshake()
            super().finish_request(request, client_address)
        except OSError:
            pass

    def shutdown_request(self, request: ssl.SSLSocket) -> None:
        super().shutdown_request(request)
        with self.connections_lock:
            self.connections.discard(request)

    def handle_error(self, request, client_address) -> None:
        print("receiver: INTERNAL_ERROR", file=sys.stderr)

    def server_close(self) -> None:
        self.receiver.stop()
        with self.connections_lock:
            for connection in self.connections:
                close_connection(connection)
        super().server_close()
        self.receiver.dialogue.stop()


def close_connection(connection: socket.socket) -> None:
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class ReceiverHandler(BaseHTTPRequestHandler):
    server: ReceiverServer
    protocol_version = "HTTP/1.1"

    def handle(self) -> None:
        self.deadline = threading.Timer(REQUEST_TIMEOUT, close_connection, (self.request,))
        self.deadline.start()
        try:
            self.close_connection = True
            self.handle_one_request()
        finally:
            self.deadline.cancel()

    def handle_expect_100(self) -> bool:
        self.send_error(417)
        return False

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self.respond(code, response("error", None, error={"code": "INVALID_REQUEST", "retryable": False}))

    def log_message(self, format: str, *args) -> None:
        # BaseHTTPRequestHandler would log the untrusted request line and remote address.
        pass

    def read_request_body(self, *, max_bytes: int = MAX_REQUEST_BYTES,
                          content_type: str = r'application/json(?:;\s*charset=(?:utf-8|"utf-8"))?') -> bytes:
        lengths = self.headers.get_all("Content-Length", [])
        if (self.headers.get_all("Transfer-Encoding") or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,10}", lengths[0])):
            raise ProtocolError("INVALID_REQUEST")
        length = int(lengths[0])
        if length > max_bytes:
            raise ProtocolError("PAYLOAD_TOO_LARGE")
        content_types = self.headers.get_all("Content-Type", [])
        if (len(content_types) != 1 or not re.fullmatch(
            content_type, content_types[0], re.IGNORECASE
        ) or self.headers.get_all("Content-Encoding")):
            raise ProtocolError("INVALID_REQUEST")
        body = self.rfile.read(length)
        if len(body) != length:
            raise ProtocolError("INVALID_REQUEST")
        self.deadline.cancel()
        return body

    def do_POST(self) -> None:
        if self.path.startswith(plugin_sync.PATH + "/"):
            self.handle_plugin_sync()
            return
        delivery_operation = DELIVERY_ROUTES.get(self.path)
        if delivery_operation is not None:
            self.handle_delivery(delivery_operation)
            return
        request_id = None
        message_id = None
        operation = ROUTES.get(self.path)
        dialogue_operation = DIALOGUE_ROUTES.get(self.path)
        receiver = self.server.receiver
        if operation is None and dialogue_operation is None:
            self.send_error(404)
            return
        if dialogue_operation is not None:
            request = None
            try:
                request = strict_object(self.read_request_body())
                validate_dialogue(request)
                kind = request["type"]
                if kind != dialogue_operation and not (dialogue_operation == "phone." and kind.startswith("phone.")):
                    raise ProtocolError("INVALID_REQUEST")
                payload, headers = receiver.dialogue_request(request, self.bearer_token(), self.credential_id())
            except ProtocolError as error:
                self.dialogue_failure(request, error.code)
                return
            except (TimeoutError, ConnectionError, ssl.SSLError):
                return
            except (OSError, sqlite3.Error):
                self.dialogue_failure(request, "INTERNAL_ERROR")
                return
            self.respond(200, payload, headers)
            return
        try:
            if operation == "pair.request":
                receiver.count_pairing_attempt()
            request = parse_json(self.read_request_body())
            candidate_id = request.get("requestId")
            if isinstance(candidate_id, str) and UUID.fullmatch(candidate_id):
                request_id = candidate_id
            candidate_message_id = request.get("messageId")
            if operation != "pair.request" and isinstance(candidate_message_id, str) and UUID.fullmatch(candidate_message_id):
                message_id = candidate_message_id
            validate_envelope(request)
            if request["operation"] != operation:
                raise ProtocolError("INVALID_REQUEST")
            authorization = self.headers.get_all("Authorization", [])
            if operation == "pair.request":
                if authorization:
                    raise ProtocolError("INVALID_REQUEST")
                if "accountAction" in request:
                    payload = receiver.authenticate_account(request)
                else:
                    payload = receiver.wait_for_pairing(request, self.request)
                status = 200
            else:
                status, payload = receiver.message(request, self.bearer_token())
        except ProtocolError as error:
            self.failure(request_id, error.code, message_id)
            return
        except (TimeoutError, ConnectionError, ssl.SSLError):
            return
        except (OSError, sqlite3.Error):
            self.failure(request_id, "INTERNAL_ERROR", message_id)
            return
        self.respond(status, payload)

    def do_GET(self) -> None:
        if self.path == plugin_sync.PATH or self.path.startswith(plugin_sync.PATH + "/"):
            self.handle_plugin_sync()
            return
        if self.path == WORKSHOP_STATUS_PATH:
            try:
                status = self.server.receiver.workshop_status(self.bearer_token(), self.credential_id())
            except ProtocolError as error:
                self.failure(None, error.code, None)
                return
            self.respond(200, status)
            return
        segment = re.fullmatch(rf"{HOST_UPDATE_PATH}/([a-f0-9]{{64}})/([0-9]{{1,8}})", self.path)
        if self.path != HOST_UPDATE_PATH and segment is None:
            self.send_error(404)
            return
        try:
            self.server.receiver.check_active_pairing(self.bearer_token(), self.credential_id())
        except ProtocolError as error:
            self.failure(None, error.code, None)
            return
        update = self.server.host_update
        if segment is None:
            self.respond(200, {"update": update.metadata if update is not None else None})
            return
        if update is None or segment[1] != update.metadata["sha256"]:
            self.send_error(404)
            return
        start = int(segment[2])
        if start % HOST_UPDATE_SEGMENT or start >= len(update.apk):
            self.send_error(416)
            return
        body = update.apk[start:start + HOST_UPDATE_SEGMENT]
        self.respond_body(206, body, "application/octet-stream", {
            "Content-Range": f"bytes {start}-{start + len(body) - 1}/{len(update.apk)}",
            "ETag": f'"{segment[1]}"',
        })

    def handle_plugin_sync(self) -> None:
        receiver = self.server.receiver
        locks = receiver.message_store.database_lock
        entry = re.fullmatch(rf"{plugin_sync.PATH}/({plugin_sync.PLUGIN_ID})/([0-9]{{1,18}})", self.path)
        mutation = re.fullmatch(rf"{plugin_sync.PATH}/({plugin_sync.PLUGIN_ID})/([0-9]{{1,18}})/(install|rollback|remove)", self.path)
        try:
            token, credential_id = self.bearer_token(), self.credential_id()
            with receiver.lock, locks:
                account_id = receiver.plugin_sync_account(token, credential_id)
                if self.command == "GET" and self.path == plugin_sync.PATH:
                    catalog = receiver.plugin_sync.catalog(account_id)
                elif self.command == "GET" and entry is not None and len(entry[1]) <= 128:
                    package = receiver.plugin_sync.download(account_id, entry[1], int(entry[2]))
                elif self.command != "POST" or mutation is None or len(mutation[1]) > 128:
                    raise ProtocolError("INVALID_REQUEST")
            if self.command == "GET":
                if entry is None:
                    self.respond(200, catalog)
                else:
                    self.respond_body(200, package, "application/octet-stream")
                return

            plugin_id, revision, action = mutation.groups()
            removing = action == "remove"
            body = self.read_request_body(
                max_bytes=0 if removing else plugin_sync.MAX_SYNC_BYTES,
                content_type="application/octet-stream",
            )
            package = None if removing else body
            metadata = receiver.plugin_sync.validate_upload(plugin_id, package) if package is not None else None
            with receiver.lock, locks:
                if receiver.plugin_sync_account(token, credential_id) != account_id:
                    raise ProtocolError("AUTH_REQUIRED")
                result = receiver.plugin_sync.change(account_id, plugin_id, int(revision), action, package, metadata)
            self.respond(200, result)
        except ProtocolError as error:
            status = PLUGIN_SYNC_HTTP_ERRORS.get(error.code, HTTP_ERRORS.get(error.code, 400))
            self.respond(status, {"error": {"code": error.code, "retryable": error.code == "INTERNAL_ERROR"}})
        except (TimeoutError, ConnectionError, ssl.SSLError):
            return
        except (OSError, sqlite3.Error):
            self.failure(None, "INTERNAL_ERROR", None)

    def bearer_token(self) -> str:
        authorization = self.headers.get_all("Authorization", [])
        if len(authorization) != 1 or not authorization[0].lower().startswith("bearer "):
            raise ProtocolError("AUTH_REQUIRED")
        token = authorization[0][7:]
        if not CREDENTIAL.fullmatch(token):
            raise ProtocolError("AUTH_REQUIRED")
        return token

    def credential_id(self) -> str:
        values = self.headers.get_all("X-Credential-Id", [])
        if len(values) != 1 or not UUID.fullmatch(values[0]):
            raise ProtocolError("AUTH_REQUIRED")
        return values[0]

    def handle_delivery(self, operation: str) -> None:
        request_id = None
        try:
            request = parse_json(self.read_request_body())
            candidate_id = request.get("requestId")
            if isinstance(candidate_id, str) and UUID.fullmatch(candidate_id):
                request_id = candidate_id
            delivery_protocol.validate(request)
            if request["type"] != operation:
                raise ProtocolError("INVALID_REQUEST")
            payload, segment = self.server.receiver.delivery_request(request, self.bearer_token(), self.credential_id())
        except (ProtocolError, DeliveryError) as error:
            self.delivery_failure(request_id, error.code)
            return
        except (TimeoutError, ConnectionError, ssl.SSLError):
            return
        except (OSError, sqlite3.Error, ValueError):
            self.delivery_failure(request_id, "INTERNAL_ERROR")
            return
        if segment is None:
            self.respond(200, payload)
        else:
            start = request["offset"]
            self.respond_body(206, segment, "application/octet-stream", {
                "Content-Range": f"bytes {start}-{start + len(segment) - 1}/{payload['sizeBytes']}",
                "ETag": f'"{payload["packageSha256"]}"',
                "X-Delivery-Id": payload["deliveryId"],
                "X-Delivery-Request-Id": request["requestId"],
            })

    def delivery_failure(self, request_id: str | None, code: str) -> None:
        if request_id is None:
            self.failure(None, code, None)
            return
        status = DELIVERY_HTTP_ERRORS.get(code, HTTP_ERRORS.get(code, 400))
        self.respond(status, delivery_error(request_id, code))

    def failure(self, request_id: str | None, code: str, message_id: str | None) -> None:
        audit(message_id, error=code)
        retryable = code in {"PAIRING_RATE_LIMITED", "INTERNAL_ERROR"}
        error = {"code": code, "retryable": retryable}
        if code == "PAIRING_RATE_LIMITED":
            error["retryAfterSeconds"] = PAIRING_RATE_WINDOW
        self.respond(HTTP_ERRORS.get(code, 400), response("error", request_id, error=error))

    def dialogue_failure(self, request: dict | None, code: str) -> None:
        status = HTTP_ERRORS.get(code, 400)
        self.respond(status, self.server.receiver.dialogue_error(request, code))

    def respond(self, status: int, payload: dict, headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.respond_body(status, body, "application/json; charset=utf-8", headers)

    def respond_body(self, status: int, body: bytes, content_type: str, headers: dict[str, str] | None = None) -> None:
        self.close_connection = True
        self.send_response_only(status)
        self.send_header("Connection", "close")
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        if headers is not None:
            for name, value in headers.items():
                self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


def display(value: dict | list) -> None:
    line = json.dumps(value, ensure_ascii=False)
    # Preserve readable Unicode while escaping terminal controls and invisible formatting characters.
    print("".join(char if char.isprintable() else json.dumps(char)[1:-1] for char in line), flush=True)


def delivery_error(request_id: str, code: str) -> dict:
    return {"deliveryVersion": 1, "type": "delivery.error", "requestId": request_id, "code": code}


def publish_from_console(receiver: Receiver, request_id: str, project_id: str, device_id: str,
                         credential_id: str, task_id: str, build_id: str, package_sha256: str) -> dict:
    if not UUID.fullmatch(request_id):
        raise ProtocolError("INVALID_REQUEST")
    try:
        if not re.fullmatch(r"[0-9]{1,16}", build_id):
            raise ProtocolError("INVALID_REQUEST")
        return receiver.publish_delivery({
            "deliveryVersion": 1, "type": "delivery.publish", "requestId": request_id,
            "sourceFingerprint": receiver.fingerprint, "projectId": project_id, "deviceId": device_id,
            "credentialId": credential_id, "taskId": task_id, "buildId": int(build_id),
            "packageSha256": package_sha256,
        })
    except (DeliveryError, ProtocolError) as error:
        code = error.code
    except (OSError, sqlite3.Error):
        code = "INTERNAL_ERROR"
    return delivery_error(request_id, code)


def revoke_from_console(receiver: Receiver, request_id: str, delivery_id: str) -> dict:
    if not UUID.fullmatch(request_id):
        raise ProtocolError("INVALID_REQUEST")
    try:
        return receiver.revoke_delivery({"deliveryVersion": 1, "type": "delivery.revoke",
                                         "requestId": request_id, "deliveryId": delivery_id})
    except (DeliveryError, ProtocolError) as error:
        return delivery_error(request_id, error.code)
    except (OSError, sqlite3.Error):
        return delivery_error(request_id, "INTERNAL_ERROR")


def console(server: ReceiverServer) -> None:
    receiver = server.receiver
    host, port = server.server_address
    status = {"state": "listening", "address": f"https://{host}:{port}",
              "serverCertificateFingerprint": receiver.fingerprint,
              "draftWorkflow": receiver.dialogue.draft_workflow.implementation,
              "dialogueWorkflow": receiver.dialogue.dialogue_workflow,
              "generationWorkflow": receiver.automatic_generation.workflow}
    display(status)
    for line in sys.stdin:
        words = line.split()
        try:
            match words:
                case ["status"]:
                    display(status)
                case ["pair"]:
                    display(receiver.open_pairing())
                case ["pending"]:
                    display(receiver.list_pending())
                case ["approve" | "reject" as action, request_id]:
                    receiver.decide(request_id, approved=action == "approve")
                    display({"decision": action, "requestId": request_id})
                case ["devices"]:
                    display(receiver.list_devices())
                case ["revoke", device_id, *reason] if len(reason) <= 1:
                    receiver.revoke(device_id, reason[0] if reason else "user_requested")
                    display({"deviceId": device_id, "status": "revoked"})
                case ["delivery", "publish", request_id, project_id, device_id, credential_id, task_id, build_id, sha256]:
                    display(publish_from_console(receiver, request_id, project_id, device_id,
                                                 credential_id, task_id, build_id, sha256))
                case ["delivery", "show", delivery_id]:
                    display(receiver.show_delivery(delivery_id))
                case ["delivery", "revoke", request_id, delivery_id]:
                    display(revoke_from_console(receiver, request_id, delivery_id))
                case ["inbox"]:
                    display(receiver.inbox())
                case ["inbox", "clear", "CONFIRM"]:
                    display({"cleared": receiver.clear_inbox()})
                case ["model", "ledger", project]:
                    display(receiver.dialogue.model_ledger(project))
                case ["model", "reconcile", request_id, charge, input_tokens, output_tokens, cached_tokens]:
                    try:
                        usage = [int(value) for value in (charge, input_tokens, output_tokens, cached_tokens)]
                    except ValueError:
                        raise ModelError("MODEL_CONFIG_INVALID") from None
                    receiver.dialogue.reconcile_model_usage(request_id, *usage)
                    display({"request_id": request_id, "status": "reconciled"})
                case ["stop"]:
                    return
                case ["help"]:
                    display({"commands": ["status", "pair", "pending", "approve REQUEST_ID",
                                          "reject REQUEST_ID", "devices", "revoke DEVICE_ID [REASON]",
                                          "delivery publish REQUEST_ID PROJECT_ID DEVICE_ID CREDENTIAL_ID TASK_ID BUILD_ID PACKAGE_SHA256",
                                          "delivery show DELIVERY_ID", "delivery revoke REQUEST_ID DELIVERY_ID",
                                          "inbox", "inbox clear CONFIRM", "model ledger PROJECT_ID",
                                          "model reconcile REQUEST_ID CHARGE_NANO_USD INPUT OUTPUT CACHED", "stop"]})
                case []:
                    continue
                case _:
                    display({"error": "UNKNOWN_COMMAND"})
        except (ProtocolError, ModelError, DeliveryError) as error:
            display({"error": error.code})
        except (OSError, sqlite3.Error):
            display({"error": "INTERNAL_ERROR"})


@contextmanager
def running_receiver(bind: str, port: int, *, model_provider: str = DEFAULT_MODEL_CONFIG.provider,
                     model_budget_nano_usd: int | None = None, generation_task_store: Path = DEFAULT_TASK_STORE,
                     generation_max_cost_micros: int = 1_000_000, host_update_apk: Path | None = None,
                     draft_workflow: str = DEFAULT_DRAFT_WORKFLOW,
                     dialogue_workflow: str = DEFAULT_DIALOGUE_WORKFLOW,
                     generation_workflow: str = DEFAULT_GENERATION_WORKFLOW):
    if generation_workflow not in PRODUCTION_WORKFLOWS:
        raise PatchWorkflowError("GENERATION_WORKFLOW_INVALID")
    graph_enabled = generation_workflow == "langgraph"
    patch_workflow = PatchWorkflow("langchain" if graph_enabled else generation_workflow)
    if graph_enabled:
        try:
            from langgraph.checkpoint.sqlite import SqliteSaver
        except ImportError as error:
            raise PatchWorkflowError("GENERATION_WORKFLOW_DEPENDENCY_MISSING") from error
    host_update = HostUpdate.load(host_update_apk) if host_update_apk is not None else None
    budget = DEFAULT_MODEL_CONFIG.budget_nano_usd if model_budget_nano_usd is None else model_budget_nano_usd
    config = Config(model_provider, MODELS[model_provider], budget)
    storage = ReceiverStorage()
    with storage.session():
        providers = {"mock": MockProvider, "openai": OpenAIProvider, "kakou": RelayProvider}
        provider = providers[config.provider]()
        context, fingerprint = storage.tls_identity()
        database_path = storage.root / "inbox.sqlite3"
        with closing(sqlite3.connect(
            database_path, isolation_level="IMMEDIATE", check_same_thread=False,
            autocommit=sqlite3.LEGACY_TRANSACTION_CONTROL,
        )) as database, ReceiverServer(
            (bind, port), context,
            Receiver(storage, fingerprint, Inbox(database), model_config=config, provider=provider,
                     providers=providers,
                     task_store=TaskStore(generation_task_store, project_max_cost_micros=generation_max_cost_micros),
                     task_max_cost_micros=generation_max_cost_micros, draft_workflow=draft_workflow,
                     dialogue_workflow=dialogue_workflow,
                     production_orchestration="langgraph" if graph_enabled else "legacy"),
            host_update,
        ) as server:
            server.receiver.dialogue.start()
            automatic_generation = AutomaticGeneration(
                server.receiver.task_store,
                Config(config.provider, config.model, MAX_PROJECT_BUDGET),
                fingerprint=server.receiver.fingerprint,
                publish_delivery=server.receiver.publish_delivery,
                patch_workflow=patch_workflow, workflow=generation_workflow,
            )
            server.receiver.automatic_generation = automatic_generation
            automatic_generation.start()
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1})
            worker.start()
            try:
                yield server
            finally:
                server.shutdown()
                worker.join()
                automatic_generation.stop()
                server.receiver.dialogue.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["start"])
    parser.add_argument("--bind", required=True, type=lan_address, help="explicit local IPv4 LAN address")
    parser.add_argument("--port", type=int, default=8443, metavar="PORT")
    parser.add_argument("--model-provider", choices=MODELS, default=DEFAULT_MODEL_CONFIG.provider)
    parser.add_argument("--model-budget-nano-usd", type=int, help="cumulative budget per project (required for real models)")
    parser.add_argument("--draft-workflow", choices=DRAFT_WORKFLOWS, default=DEFAULT_DRAFT_WORKFLOW,
                        help="desktop dialogue draft workflow (default: %(default)s)")
    parser.add_argument("--dialogue-workflow", choices=DIALOGUE_WORKFLOWS, default=DEFAULT_DIALOGUE_WORKFLOW,
                        help="desktop dialogue orchestration (default: %(default)s)")
    parser.add_argument("--generation-workflow", choices=PRODUCTION_WORKFLOWS, default=DEFAULT_GENERATION_WORKFLOW,
                        help="desktop initial and repair patch workflow (default: %(default)s)")
    parser.add_argument("--generation-task-store", type=Path, default=DEFAULT_TASK_STORE,
                        help="persistent confirmed-spec task ledger")
    parser.add_argument("--generation-max-cost-micros", type=int, default=1_000_000,
                        help="per-task generation budget in USD micros")
    parser.add_argument("--host-update-apk", type=Path, help="offer this host APK to paired devices")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if args.model_provider != "mock" and args.model_budget_nano_usd is None:
        parser.error("--model-budget-nano-usd is required for real models")
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        with running_receiver(args.bind, args.port, model_provider=args.model_provider,
                              model_budget_nano_usd=args.model_budget_nano_usd,
                              generation_task_store=args.generation_task_store,
                              generation_max_cost_micros=args.generation_max_cost_micros,
                              host_update_apk=args.host_update_apk, draft_workflow=args.draft_workflow,
                              dialogue_workflow=args.dialogue_workflow,
                              generation_workflow=args.generation_workflow) as server:
            try:
                console(server)
            except KeyboardInterrupt:
                pass
        display({"state": "stopped"})
        return 0
    except ModelError as error:
        print(f"receiver: {error.code}", file=sys.stderr)
    except (DraftWorkflowError, DialogueGraphError, PatchWorkflowError) as error:
        print(f"receiver: {error}. Install scripts/requirements-desktop-console.txt.", file=sys.stderr)
    except StorageError as error:
        print(f"receiver: {error}", file=sys.stderr)
    except HostUpdateError as error:
        print(f"receiver: {error}", file=sys.stderr)
    except (OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired):
        print("receiver: STARTUP_FAILED", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
