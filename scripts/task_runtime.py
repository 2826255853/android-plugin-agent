"""Local task ledger and bounded tools; no model or code execution.

Only the trusted coordinator uses TaskStore lifecycle/accounting methods.
Untrusted agent requests enter through TaskStore.tool, never through a shell.
The store and workspace parent must be private to that coordinator. Path checks
are not an OS sandbox against another process that can rewrite those parents.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from spec_workflow import SpecError, validate_spec


DEFAULT_STORE = Path(__file__).resolve().parents[1] / "desktop-tasks"
ACTIVE = {"generating", "validating"}
TERMINAL = {"failed", "cancelled", "stopped", "built"}
TOOLS = {"read_spec", "read_file", "apply_patch", "validate_spec", "run_tests"}
FILE_BYTES = 256 * 1024
WORKSPACE_BYTES = 2 * 1024 * 1024
FILE_COUNT = 64
INPUT_BYTES = 512 * 1024
MODEL_CALLS = 32
SECURITY_ERRORS = {"WORKSPACE_ESCAPE", "WORKSPACE_UNSAFE", "TASK_ID_MISMATCH", "TOOL_NOT_ALLOWED",
                   "PERMISSION_DENIED", "RESOURCE_HASH_MISMATCH", "PACKAGE_CORRUPT",
                   "PATCH_PATH_NOT_ALLOWED", "PATCH_CAPABILITY_NOT_ALLOWED"}
GENERATION_GRAPH_VERSION = "production-v1"
TASK_ID = re.compile(r"task-[0-9a-f]{32}")
CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
PART = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
RESERVED = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", re.I)


class TaskError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def need(condition: Any, code: str) -> None:
    if not condition:
        raise TaskError(code)


def build_retry_error(task, *, confirmed, stage):
    if (task["status"] != "stopped" or task["stop_code"] != "REPEATED_ERROR"
            or task["reserved_micros"] != 0 or not confirmed or stage not in {"building", "testing"}):
        return "BUILD_RETRY_NOT_ALLOWED"
    if task["spent_micros"] >= json.loads(task["limits_json"])["maxCostMicros"]:
        return "COST_LIMIT"
    return None


def encoded(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def integer(value: Any, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def no_links(path: Path) -> None:
    """Reject symlinks, Windows junctions/reparse points and hardlinked files."""
    for part in (*reversed(path.parents), path):
        if not os.path.lexists(part):
            continue
        info = part.lstat()
        need(not stat.S_ISLNK(info.st_mode), "WORKSPACE_ESCAPE")
        need(not (getattr(info, "st_file_attributes", 0) & 0x400), "WORKSPACE_ESCAPE")
        need(not stat.S_ISREG(info.st_mode) or info.st_nlink == 1, "WORKSPACE_ESCAPE")


class TaskStore:
    def __init__(self, root: Path = DEFAULT_STORE, *, clock: Callable[[], float] = time.time,
                 project_max_cost_micros: int = 1_000_000) -> None:
        self.root = Path(os.path.abspath(root))
        self.clock = clock
        need(integer(project_max_cost_micros, 1, 10**12), "INVALID_PROJECT_COST_LIMIT")
        self.project_max_cost_micros = project_max_cost_micros
        no_links(self.root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.workspaces = self.root / "workspaces"
        no_links(self.workspaces)
        self.workspaces.mkdir(exist_ok=True)
        self.database = self.root / "tasks.sqlite3"
        no_links(self.database)
        with self._transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, spec_version INTEGER NOT NULL,
                    spec_sha256 TEXT NOT NULL, spec_json TEXT NOT NULL, status TEXT NOT NULL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL, started_at REAL,
                    deadline REAL, finished_at REAL, limits_json TEXT NOT NULL, spent_micros INTEGER NOT NULL DEFAULT 0,
                    reserved_micros INTEGER NOT NULL DEFAULT 0, repair_rounds INTEGER NOT NULL DEFAULT 0,
                    tool_calls INTEGER NOT NULL DEFAULT 0, model_calls INTEGER NOT NULL DEFAULT 0,
                    last_error_fp TEXT, last_error_round INTEGER, stop_code TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                    at REAL NOT NULL, stage TEXT NOT NULL, code TEXT NOT NULL, details_json TEXT NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES tasks(id)
                );
                CREATE INDEX IF NOT EXISTS task_events ON events(task_id, seq);
                CREATE TABLE IF NOT EXISTS model_calls (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, reserved INTEGER NOT NULL,
                    actual INTEGER, request_id TEXT, status TEXT NOT NULL DEFAULT 'reserved',
                    FOREIGN KEY(task_id) REFERENCES tasks(id)
                );
                CREATE TABLE IF NOT EXISTS graph_model_steps (
                    task_id TEXT NOT NULL REFERENCES tasks(id), repair_round INTEGER NOT NULL,
                    call_id TEXT NOT NULL UNIQUE REFERENCES model_calls(id),
                    request_sha256 TEXT NOT NULL, candidate_json TEXT, error_code TEXT,
                    PRIMARY KEY(task_id, repair_round)
                );
                CREATE TABLE IF NOT EXISTS patches (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, path TEXT NOT NULL,
                    before_sha256 TEXT, after_sha256 TEXT NOT NULL, before_content BLOB, after_content BLOB NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES tasks(id)
                );
                CREATE TABLE IF NOT EXISTS builds (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                    repair_round INTEGER NOT NULL, report_json TEXT NOT NULL,
                    package BLOB, FOREIGN KEY(task_id) REFERENCES tasks(id)
                );
                CREATE TABLE IF NOT EXISTS build_claims (
                    task_id TEXT PRIMARY KEY, repair_round INTEGER NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES tasks(id)
                );
                CREATE TABLE IF NOT EXISTS confirmation_tasks (
                    confirmation_event_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                    spec_version INTEGER NOT NULL, spec_sha256 TEXT NOT NULL,
                    task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
                    UNIQUE(project_id, spec_version)
                );
                CREATE TABLE IF NOT EXISTS automatic_delivery_targets (
                    task_id TEXT PRIMARY KEY REFERENCES confirmation_tasks(task_id),
                    request_id TEXT NOT NULL UNIQUE,
                    source_fingerprint TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    credential_id TEXT NOT NULL,
                    failure_code TEXT
                );
                CREATE TABLE IF NOT EXISTS candidate_deliveries (
                    id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, request_json TEXT NOT NULL,
                    build_id INTEGER NOT NULL REFERENCES builds(seq),
                    receipt_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('offered', 'expired', 'revoked')),
                    state_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS candidate_delivery_scope ON candidate_deliveries (
                    json_extract(receipt_json, '$.sourceFingerprint'), json_extract(receipt_json, '$.deviceId'),
                    json_extract(receipt_json, '$.credentialId'), json_extract(receipt_json, '$.projectId'), id
                ) WHERE status = 'offered';
                CREATE TABLE IF NOT EXISTS candidate_revocations (
                    request_id TEXT PRIMARY KEY, delivery_id TEXT NOT NULL REFERENCES candidate_deliveries(id)
                );
                CREATE TABLE IF NOT EXISTS project_model_budgets (
                    project_id TEXT PRIMARY KEY, max_cost_micros INTEGER NOT NULL
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT OR IGNORE INTO project_model_budgets(project_id, max_cost_micros)
                SELECT DISTINCT project_id, ? FROM tasks""", (self.project_max_cost_micros,))
            columns = {row[1] for row in db.execute("PRAGMA table_info(model_calls)")}
            if "request_id" not in columns:
                db.execute("ALTER TABLE model_calls ADD COLUMN request_id TEXT")
            if "status" not in columns:
                db.execute("ALTER TABLE model_calls ADD COLUMN status TEXT NOT NULL DEFAULT 'reserved'")

            task_columns = {row[1] for row in db.execute("PRAGMA table_info(tasks)")}
            if "orchestration" not in task_columns:
                db.execute("ALTER TABLE tasks ADD COLUMN orchestration TEXT")
                db.execute("ALTER TABLE tasks ADD COLUMN graph_version TEXT")
                db.execute("UPDATE tasks SET orchestration = 'legacy'")

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        no_links(self.database)
        db = sqlite3.connect(self.database, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _task(self, db: sqlite3.Connection, task_id: str) -> dict[str, Any]:
        need(isinstance(task_id, str) and TASK_ID.fullmatch(task_id), "INVALID_TASK_ID")
        row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        need(row is not None, "TASK_NOT_FOUND")
        return dict(row)

    def _event(self, db: sqlite3.Connection, task: dict[str, Any], code: str, **details: Any) -> None:
        db.execute("INSERT INTO events(task_id, at, stage, code, details_json) VALUES (?, ?, ?, ?, ?)",
                   (task["id"], self.clock(), task["status"], code, encoded(details).decode("utf-8")))
        db.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (self.clock(), task["id"]))

    def _stop(self, db: sqlite3.Connection, task: dict[str, Any], code: str, *, status: str = "stopped") -> None:
        # Terminal outcomes are immutable, including when late billing arrives.
        if task["status"] in TERMINAL:
            return
        self._event(db, task, code, repairRound=task["repair_rounds"])
        finished = self.clock()
        db.execute("UPDATE tasks SET status = ?, stop_code = ?, finished_at = ? WHERE id = ?",
                   (status, code, finished, task["id"]))
        task.update(status=status, stop_code=code, finished_at=finished)

    def _guard(self, db: sqlite3.Connection, task: dict[str, Any]) -> str | None:
        if task["status"] in TERMINAL:
            return "TASK_TERMINAL"
        if task["status"] not in ACTIVE:
            return "TASK_NOT_RUNNING"
        if self.clock() >= task["deadline"]:
            self._stop(db, task, "TIME_LIMIT")
            return "TIME_LIMIT"
        limits = json.loads(task["limits_json"])
        if task["spent_micros"] >= limits["maxCostMicros"]:
            self._stop(db, task, "COST_LIMIT")
            return "COST_LIMIT"
        return None

    @staticmethod
    def _result(task: dict[str, Any], code: str | None = None, **result: Any) -> dict[str, Any]:
        return {"taskId": task["id"], "status": task["status"], "ok": code is None,
                "deliverable": False, **({"code": code} if code else {}), **result}

    def create(self, spec: dict[str, Any], *, max_cost_micros: int,
               max_duration_seconds: int = 600, max_repair_rounds: int = 3,
               max_tool_calls: int = 128) -> dict[str, Any]:
        try:
            payload = encoded(spec)
            need(len(payload) <= FILE_BYTES, "SPEC_TOO_LARGE")
            validate_spec(spec, require_confirmable=True)
        except (SpecError, TypeError, ValueError, RecursionError) as exc:
            if isinstance(exc, TaskError):
                raise
            raise TaskError("INVALID_SPEC") from exc
        need(spec["status"] == "confirmed", "SPEC_NOT_CONFIRMED")
        need(integer(max_cost_micros, 1, 10**12), "INVALID_COST_LIMIT")
        need(integer(max_duration_seconds, 1, 600), "INVALID_TIME_LIMIT")
        need(integer(max_repair_rounds, 0, 3), "INVALID_REPAIR_LIMIT")
        need(integer(max_tool_calls, 1, 128), "INVALID_TOOL_LIMIT")
        limits = {"maxCostMicros": max_cost_micros, "currency": "USD",
                  "maxDurationSeconds": max_duration_seconds, "maxRepairRounds": max_repair_rounds,
                  "maxToolCalls": max_tool_calls}
        task_id = "task-" + uuid.uuid4().hex
        now = self.clock()
        with self._transaction() as db:
            existing = db.execute("SELECT spec_sha256 FROM tasks WHERE project_id = ? AND spec_version = ?",
                                  (spec["projectId"], spec["version"])).fetchone()
            need(existing is None or existing[0] == digest(payload), "SPEC_VERSION_CONFLICT")
            db.execute("""INSERT INTO tasks(id, project_id, spec_version, spec_sha256, spec_json,
                       status, created_at, updated_at, limits_json) VALUES (?, ?, ?, ?, ?, 'ready', ?, ?, ?)""",
                       (task_id, spec["projectId"], spec["version"], digest(payload), payload.decode("utf-8"),
                        now, now, encoded(limits).decode("utf-8")))
            db.execute("INSERT OR IGNORE INTO project_model_budgets(project_id, max_cost_micros) VALUES (?, ?)",
                       (spec["projectId"], self.project_max_cost_micros))
            task = self._task(db, task_id)
            self._event(db, task, "TASK_CREATED")
        return self.inspect(task_id)

    def bind_confirmed_spec(self, spec: dict[str, Any], *, confirmation_event_id: str,
                            expected_sha256: str, max_cost_micros: int,
                            max_duration_seconds: int = 600, max_repair_rounds: int = 3,
                            max_tool_calls: int = 128, delivery_target: dict[str, str] | None = None) -> dict[str, Any]:
        """Idempotently bind one persisted confirmation event to its task snapshot."""
        need(isinstance(confirmation_event_id, str) and 1 <= len(confirmation_event_id) <= 128,
             "INVALID_CONFIRMATION_EVENT")
        payload = encoded(spec)
        need(digest(payload) == expected_sha256, "SPEC_SHA256_MISMATCH")
        need(len(payload) <= FILE_BYTES, "SPEC_TOO_LARGE")
        try:
            validate_spec(spec, require_confirmable=True)
        except (SpecError, TypeError, ValueError, RecursionError) as exc:
            raise TaskError("INVALID_SPEC") from exc
        need(spec["status"] == "confirmed", "SPEC_NOT_CONFIRMED")
        need(integer(max_cost_micros, 1, 10**12), "INVALID_COST_LIMIT")
        need(integer(max_duration_seconds, 1, 600), "INVALID_TIME_LIMIT")
        need(integer(max_repair_rounds, 0, 3), "INVALID_REPAIR_LIMIT")
        need(integer(max_tool_calls, 1, 128), "INVALID_TOOL_LIMIT")
        project_id, version = spec["projectId"], spec["version"]
        limits = {"maxCostMicros": max_cost_micros, "currency": "USD",
                  "maxDurationSeconds": max_duration_seconds, "maxRepairRounds": max_repair_rounds,
                  "maxToolCalls": max_tool_calls}
        with self._transaction() as db:
            existing = db.execute("""SELECT c.*, t.spec_json FROM confirmation_tasks c
                JOIN tasks t ON t.id = c.task_id WHERE c.confirmation_event_id = ?""",
                                  (confirmation_event_id,)).fetchone()
            if existing is not None:
                need(existing["project_id"] == project_id and existing["spec_version"] == version
                     and existing["spec_sha256"] == expected_sha256
                     and existing["spec_json"] == payload.decode("utf-8"), "CONFIRMATION_EVENT_CONFLICT")
                task_id = existing["task_id"]
            else:
                conflict = db.execute("SELECT * FROM confirmation_tasks WHERE project_id = ? AND spec_version = ?",
                                      (project_id, version)).fetchone()
                need(conflict is None, "SPEC_VERSION_CONFLICT")
                task_id = "task-" + uuid.uuid4().hex
                now = self.clock()
                db.execute("""INSERT INTO tasks(id, project_id, spec_version, spec_sha256, spec_json,
                    status, created_at, updated_at, limits_json) VALUES (?, ?, ?, ?, ?, 'ready', ?, ?, ?)""",
                           (task_id, project_id, version, expected_sha256, payload.decode("utf-8"),
                            now, now, encoded(limits).decode("utf-8")))
                self._bind_production_graph(db, task_id)
                db.execute("""INSERT INTO confirmation_tasks(confirmation_event_id, project_id,
                    spec_version, spec_sha256, task_id) VALUES (?, ?, ?, ?, ?)""",
                           (confirmation_event_id, project_id, version, expected_sha256, task_id))
                db.execute("INSERT OR IGNORE INTO project_model_budgets(project_id, max_cost_micros) VALUES (?, ?)",
                           (project_id, self.project_max_cost_micros))
                task = self._task(db, task_id)
                self._event(db, task, "CONFIRMED_SPEC_BOUND", confirmationEventId=confirmation_event_id,
                            specVersion=version, specSha256=expected_sha256)
            if delivery_target is not None:
                target = (delivery_target["requestId"], delivery_target["sourceFingerprint"],
                          delivery_target["deviceId"], delivery_target["credentialId"])
                db.execute("""INSERT INTO automatic_delivery_targets
                    (task_id, request_id, source_fingerprint, device_id, credential_id)
                    VALUES (?, ?, ?, ?, ?) ON CONFLICT(task_id) DO NOTHING""", (task_id, *target))
                stored_target = db.execute("""SELECT request_id, source_fingerprint, device_id, credential_id
                    FROM automatic_delivery_targets WHERE task_id = ?""", (task_id,)).fetchone()
                need(tuple(stored_target) == target, "CONFIRMATION_EVENT_CONFLICT")
        return self.inspect(task_id)

    def _start(self, db: sqlite3.Connection, task: dict[str, Any]) -> str | None:
        path = self.workspaces / task["id"]
        try:
            no_links(path)
            path.mkdir(exist_ok=False)
        except (TaskError, OSError):
            self._stop(db, task, "WORKSPACE_UNSAFE")
            return "WORKSPACE_UNSAFE"
        now = self.clock()
        deadline = now + json.loads(task["limits_json"])["maxDurationSeconds"]
        db.execute("UPDATE tasks SET started_at = ?, deadline = ?, status = 'generating' WHERE id = ?",
                   (now, deadline, task["id"]))
        task.update(status="generating", started_at=now, deadline=deadline)
        return None

    def transition(self, task_id: str, target: str) -> dict[str, Any]:
        with self._transaction() as db:
            task = self._task(db, task_id)
            if task["status"] == "ready" and target == "generating":
                error = self._start(db, task)
                if error:
                    return self._result(task, error)
            else:
                error = self._guard(db, task)
                if error:
                    return self._result(task, error)
                if target == "failed":
                    self._stop(db, task, "TASK_FAILED", status="failed")
                    return self._result(task)
                if (task["status"], target) not in {("generating", "validating"), ("validating", "generating")}:
                    self._event(db, task, "STATUS_NOT_ALLOWED")
                    return self._result(task, "STATUS_NOT_ALLOWED")
                db.execute("UPDATE tasks SET status = ? WHERE id = ?", (target, task_id))
                task["status"] = target
            self._event(db, task, "STATE_CHANGED", target=target)
            return self._result(task)

    def cancel(self, task_id: str) -> dict[str, Any]:
        with self._transaction() as db:
            task = self._task(db, task_id)
            self._stop(db, task, "USER_CANCELLED", status="cancelled")
            return self._result(task)

    def inspect(self, task_id: str) -> dict[str, Any]:
        with self._transaction() as db:
            task = self._task(db, task_id)
            self._guard(db, task)
            task = self._task(db, task_id)
            events = [dict(row) for row in db.execute("SELECT * FROM events WHERE task_id = ? ORDER BY seq", (task_id,))]
            for event in events:
                event["details"] = json.loads(event.pop("details_json"))
            calls = [dict(row) for row in db.execute(
                "SELECT id, reserved, actual, request_id, status FROM model_calls WHERE task_id = ? ORDER BY rowid",
                (task_id,))]
            patches = [dict(row) for row in db.execute(
                "SELECT seq, path, before_sha256, after_sha256 FROM patches WHERE task_id = ? ORDER BY seq", (task_id,))]
            builds = [json.loads(row[0]) for row in db.execute(
                "SELECT report_json FROM builds WHERE task_id = ? ORDER BY seq", (task_id,))]
            binding = db.execute("SELECT confirmation_event_id FROM confirmation_tasks WHERE task_id = ?",
                                 (task_id,)).fetchone()
            project_budget = db.execute("""SELECT p.max_cost_micros,
                COALESCE(SUM(t.spent_micros), 0), COALESCE(SUM(t.reserved_micros), 0)
                FROM project_model_budgets p LEFT JOIN tasks t ON t.project_id = p.project_id
                WHERE p.project_id = ? GROUP BY p.project_id""", (task["project_id"],)).fetchone()
            elapsed = 0 if task["started_at"] is None else max(0, (task["finished_at"] or self.clock()) - task["started_at"])
            return self._result(task, projectId=task["project_id"], specVersion=task["spec_version"],
                                specSha256=task["spec_sha256"], limits=json.loads(task["limits_json"]),
                                confirmationEventId=binding[0] if binding else None,
                                orchestration=task["orchestration"], graphVersion=task["graph_version"],
                                startedAt=task["started_at"], deadline=task["deadline"],
                                finishedAt=task["finished_at"], elapsedSeconds=elapsed, patches=patches,
                                spentMicros=task["spent_micros"], reservedMicros=task["reserved_micros"],
                                projectBudget={"maxCostMicros": project_budget[0],
                                               "spentMicros": project_budget[1],
                                               "reservedMicros": project_budget[2]},
                                repairRounds=task["repair_rounds"], toolCalls=task["tool_calls"],
                                stopCode=task["stop_code"], events=events, modelCalls=calls, builds=builds)

    def confirmation_status(self, event_id: str, project_id: str, version: int, sha256: str) -> dict | None:
        """Read the current stage of the exact task bound to a phone confirmation."""
        no_links(self.database)
        with closing(sqlite3.connect(self.database, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            task = db.execute("""SELECT t.* FROM confirmation_tasks c JOIN tasks t ON t.id = c.task_id
                WHERE c.confirmation_event_id = ? AND c.project_id = ? AND c.spec_version = ? AND c.spec_sha256 = ?""",
                             (event_id, project_id, version, sha256)).fetchone()
            if task is None or task["status"] not in ACTIVE | TERMINAL | {"ready"}:
                return None
            result = {"status": task["status"]}
            if task["status"] in {"failed", "stopped"}:
                build = db.execute("""SELECT repair_round, report_json FROM builds WHERE task_id = ?
                    ORDER BY repair_round DESC LIMIT 1""", (task["id"],)).fetchone()
                report = json.loads(build["report_json"]) if build else {}
                current_stage = report.get("stage") if build and build["repair_round"] == task["repair_rounds"] else None
                result.update(reason=task["stop_code"], buildFailure=report.get("code"),
                              canRetry=build_retry_error(task, confirmed=True, stage=current_stage) is None)
            return result

    @staticmethod
    def _bind_production_graph(db, task_id, version=GENERATION_GRAPH_VERSION):
        db.execute("UPDATE tasks SET orchestration = 'langgraph', graph_version = ? WHERE id = ?",
                   (version, task_id))

    def handoff_production(self, task_id: str | None = None) -> None:
        """Reconcile unfinished work after the phase 5 executors have exited."""
        with self._transaction() as db:
            tasks = db.execute("""
                SELECT * FROM tasks t WHERE t.orchestration IS NOT 'langgraph'
                    AND (? IS NULL OR t.id = ?)
                    AND (t.status IN ('ready', 'generating', 'validating', 'built')
                        OR EXISTS (SELECT 1 FROM model_calls c WHERE c.task_id = t.id AND c.status = 'reserved'))
            """, (task_id, task_id)).fetchall()
            for row in tasks:
                task = dict(row)
                for call in db.execute("SELECT id FROM model_calls WHERE task_id = ? AND status = 'reserved'",
                                       (task["id"],)).fetchall():
                    # The old ledger did not distinguish reservation from dispatch.
                    self._mark_model_call_uncertain(db, task, call["id"], "MODEL_USAGE_UNCERTAIN")
                if task["status"] in ACTIVE:
                    self._stop(db, task, "PROCESS_INTERRUPTED")
                elif task["status"] == "ready" or (task["status"] == "built" and db.execute("""
                    SELECT 1 FROM automatic_delivery_targets a JOIN builds b
                        ON b.task_id = a.task_id AND b.repair_round = ?
                    WHERE a.task_id = ? AND a.failure_code IS NULL AND b.package IS NOT NULL
                        AND NOT EXISTS (SELECT 1 FROM candidate_deliveries d WHERE d.request_id = a.request_id)
                """, (task["repair_rounds"], task["id"])).fetchone()):
                    self._bind_production_graph(db, task["id"])
                    self._event(db, task, "PRODUCTION_GRAPH_BOUND", graphVersion=GENERATION_GRAPH_VERSION)

    def claim_build(self, task_id: str, *, graph: bool = False) -> dict[str, Any]:
        """Claim one coordinator per task/round, including after process restart."""
        with self._transaction() as db:
            task = self._task(db, task_id)
            if graph and task["orchestration"] != "langgraph":
                return self._result(task, "GENERATION_WORKFLOW_CONFLICT")
            if task["status"] == "ready":
                error = self._start(db, task)
                if error:
                    return self._result(task, error)
                self._event(db, task, "STATE_CHANGED", target="generating")
            else:
                error = self._guard(db, task)
                if error:
                    return self._result(task, error)
            if task["last_error_round"] == task["repair_rounds"]:
                return self._result(task, "REPAIR_REQUIRED")
            claim = db.execute("SELECT repair_round FROM build_claims WHERE task_id = ?", (task_id,)).fetchone()
            if claim is not None and claim[0] == task["repair_rounds"]:
                return self._result(task, None if graph else "BUILD_IN_PROGRESS")
            db.execute("INSERT OR REPLACE INTO build_claims(task_id, repair_round) VALUES (?, ?)",
                       (task_id, task["repair_rounds"]))
            self._event(db, task, "BUILD_CLAIMED", repairRound=task["repair_rounds"])
            return self._result(task)

    def save_build(self, task_id: str, report: dict[str, Any], package: bytes | None = None) -> dict[str, Any]:
        """Trusted pure-data builder only; never an Agent tool or publication gate.

        The immutable package snapshot lives in SQLite, outside Agent paths.
        Cancellation and finalization share a transaction, so a cancelled task
        cannot acquire a successful artifact. External execution is not enabled.
        """
        with self._transaction() as db:
            task = self._task(db, task_id)
            if package is not None:
                error = self._guard(db, task)
                if error:
                    return self._result(task, error)
            else:
                # Retain the phase diagnostic even when a quota, cancellation
                # or deadline has already frozen the terminal outcome.
                need(task["status"] in ACTIVE | {"failed", "cancelled", "stopped"}, "INVALID_BUILD_REPORT")
            need(report.get("taskId") == task_id and report.get("specSha256") == task["spec_sha256"], "INVALID_BUILD_REPORT")
            need(type(report.get("ok")) is bool and report.get("deliverable") is False, "INVALID_BUILD_REPORT")
            need(len(encoded(report)) <= FILE_BYTES, "INVALID_BUILD_REPORT")
            need(db.execute("SELECT 1 FROM builds WHERE task_id = ? AND repair_round = ?",
                            (task_id, task["repair_rounds"])).fetchone() is None, "BUILD_REPORT_EXISTS")
            if package is not None:
                need(report["ok"] and task["status"] == "validating" and task["last_error_round"] != task["repair_rounds"], "INVALID_BUILD_REPORT")
                need(type(package) is bytes and len(package) <= WORKSPACE_BYTES, "INVALID_BUILD_REPORT")
                need(report.get("artifact", {}).get("sha256") == digest(package), "INVALID_BUILD_REPORT")
                need(task["reserved_micros"] == 0, "UNSETTLED_MODEL_CALLS")
                error = self._guard(db, task)
                if error:
                    return self._result(task, error)
                finished = self.clock()
                db.execute("UPDATE tasks SET status = 'built', finished_at = ? WHERE id = ?", (finished, task_id))
                task.update(status="built", finished_at=finished)
            else:
                need(not report["ok"], "INVALID_BUILD_REPORT")
            db.execute("INSERT INTO builds(task_id, repair_round, report_json, package) VALUES (?, ?, ?, ?)",
                       (task_id, task["repair_rounds"], encoded(report).decode("utf-8"), package))
            self._event(db, task, "BUILD_PASSED" if package is not None else "BUILD_FAILED",
                        buildStage=report["stage"], repairRound=task["repair_rounds"],
                        artifactSha256=digest(package) if package is not None else None,
                        errorCode=report.get("code"))
            return self._result(task)

    def ready_tasks(self) -> list[str]:
        """Return pending task IDs in creation order for the desktop executor."""
        with self._transaction() as db:
            return [row[0] for row in db.execute(
                "SELECT id FROM tasks WHERE status = 'ready' ORDER BY created_at, id")]

    def resumable_graph_tasks(self) -> list[str]:
        with self._transaction() as db:
            return [row[0] for row in db.execute("""
                SELECT id FROM tasks WHERE orchestration = 'langgraph' AND (
                    status IN ('generating', 'validating') OR EXISTS (
                        SELECT 1 FROM graph_model_steps s JOIN model_calls c ON c.id = s.call_id
                        WHERE s.task_id = tasks.id AND s.repair_round = tasks.repair_rounds
                            AND c.status IN ('reserved', 'dispatched')
                    )
                ) ORDER BY created_at, id
            """)]

    def retry_build(self, task_id: str) -> dict[str, Any]:
        """Queue a fresh attempt after an operator fixes a repeated build error."""
        with self._transaction() as db:
            task = self._task(db, task_id)
            binding = db.execute("SELECT confirmation_event_id FROM confirmation_tasks WHERE task_id = ?",
                                 (task_id,)).fetchone()
            build = db.execute("SELECT report_json FROM builds WHERE task_id = ? AND repair_round = ?",
                               (task_id, task["repair_rounds"])).fetchone()
            error = build_retry_error(task, confirmed=binding is not None,
                                      stage=json.loads(build[0])["stage"] if build is not None else None)
            if error:
                raise TaskError(error)
            limits = json.loads(task["limits_json"])
            limits["maxCostMicros"] -= task["spent_micros"]
            successor = "task-" + uuid.uuid4().hex
            now = self.clock()
            db.execute("""INSERT INTO tasks(id, project_id, spec_version, spec_sha256, spec_json,
                status, created_at, updated_at, limits_json) VALUES (?, ?, ?, ?, ?, 'ready', ?, ?, ?)""",
                       (successor, task["project_id"], task["spec_version"], task["spec_sha256"], task["spec_json"],
                        now, now, encoded(limits).decode("utf-8")))
            version = task["graph_version"] if task["orchestration"] == "langgraph" else GENERATION_GRAPH_VERSION
            self._bind_production_graph(db, successor, version)
            # The target references confirmation_tasks.task_id. Move both links atomically.
            db.execute("PRAGMA defer_foreign_keys = ON")
            db.execute("UPDATE confirmation_tasks SET task_id = ? WHERE task_id = ?", (successor, task_id))
            db.execute("UPDATE automatic_delivery_targets SET task_id = ? WHERE task_id = ?", (successor, task_id))
            retried = self._task(db, successor)
            self._event(db, retried, "BUILD_RETRY_QUEUED", previousTaskId=task_id,
                        confirmationEventId=binding[0])
            return self._result(retried)

    def pending_automatic_deliveries(self, fingerprint: str, *, task_id: str | None = None) -> list[dict[str, Any]]:
        with self._transaction() as db:
            return [dict(row) for row in db.execute("""
                SELECT a.request_id AS requestId, a.source_fingerprint AS sourceFingerprint,
                       a.device_id AS deviceId, a.credential_id AS credentialId, t.id AS taskId,
                       t.project_id AS projectId, b.seq AS buildId,
                       json_extract(b.report_json, '$.artifact.sha256') AS packageSha256
                FROM automatic_delivery_targets a JOIN tasks t ON t.id = a.task_id
                JOIN builds b ON b.task_id = t.id AND b.repair_round = t.repair_rounds
                WHERE a.source_fingerprint = ? AND a.failure_code IS NULL
                    AND (? IS NULL OR a.task_id = ?)
                    AND t.status = 'built' AND b.package IS NOT NULL
                    AND NOT EXISTS (SELECT 1 FROM candidate_deliveries d WHERE d.request_id = a.request_id)
                ORDER BY b.seq
            """, (fingerprint, task_id, task_id))]

    def fail_automatic_delivery(self, request_id: str, code: str) -> None:
        with self._transaction() as db:
            db.execute("UPDATE automatic_delivery_targets SET failure_code = ? WHERE request_id = ?",
                       (code, request_id))

    def export_build(self, task_id: str) -> Path:
        """Materialize the retained built snapshot at a fixed trusted path."""
        with self._transaction() as db:
            task = self._task(db, task_id)
            need(task["status"] == "built", "BUILD_NOT_AVAILABLE")
            row = db.execute("SELECT package, report_json FROM builds WHERE task_id = ? AND package IS NOT NULL ORDER BY seq DESC LIMIT 1", (task_id,)).fetchone()
            need(row is not None, "BUILD_NOT_AVAILABLE")
            payload = bytes(row["package"])
            report = json.loads(row["report_json"])
            need(digest(payload) == report["artifact"]["sha256"], "RESOURCE_HASH_MISMATCH")
            destination = self.root / "artifacts" / (task_id + ".zip")
            no_links(destination)
            destination.parent.mkdir(exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".build-", dir=destination.parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, destination)
            finally:
                Path(temporary).unlink(missing_ok=True)
            return destination

    def sweep(self, *, recover: bool = False) -> list[dict[str, Any]]:
        """Trusted supervisor tick; recover only after the previous worker exited."""
        with self._transaction() as db:
            ids = [row[0] for row in db.execute("SELECT id FROM tasks WHERE status IN ('generating', 'validating')")]
            for task_id in ids:
                task = self._task(db, task_id)
                self._guard(db, task)
                if recover and task["orchestration"] != "langgraph":
                    self._stop(db, task, "PROCESS_INTERRUPTED")
        return [self.inspect(task_id) for task_id in ids]

    def record_failure(self, task_id: str, stage: str, code: str, *, path: str | None = None,
                       check: str | None = None, stop: bool = False) -> dict[str, Any]:
        need(stage in {"generating", "validating", "manifest", "building", "testing"}
             and isinstance(code, str) and CODE.fullmatch(code), "INVALID_FAILURE")
        need(check is None or (isinstance(check, str) and re.fullmatch(r"[a-z0-9_]{1,64}", check)), "INVALID_FAILURE")
        with self._transaction() as db:
            task = self._task(db, task_id)
            error = self._guard(db, task)
            if error:
                return self._result(task, error)
            if task["last_error_round"] == task["repair_rounds"] and code not in SECURITY_ERRORS:
                return self._result(task, "ROUND_ALREADY_RECORDED")
            if path is not None:
                self._path(task, path)
            fp = digest(encoded({"stage": stage, "code": code, "path": path, "check": check}))
            self._event(db, task, "ROUND_FAILED", failureStage=stage, errorCode=code,
                        fingerprint=fp, repairRound=task["repair_rounds"], path=path, check=check)
            db.execute("UPDATE tasks SET last_error_fp = ?, last_error_round = ? WHERE id = ?",
                       (fp, task["repair_rounds"], task_id))
            if stop or code in SECURITY_ERRORS:
                self._stop(db, task, code)
            elif task["last_error_fp"] == fp and task["last_error_round"] == task["repair_rounds"] - 1:
                self._stop(db, task, "REPEATED_ERROR")
            elif task["repair_rounds"] >= json.loads(task["limits_json"])["maxRepairRounds"]:
                self._stop(db, task, "REPAIR_LIMIT")
            return self._result(task)

    def begin_repair(self, task_id: str) -> dict[str, Any]:
        with self._transaction() as db:
            task = self._task(db, task_id)
            error = self._guard(db, task)
            if error:
                return self._result(task, error)
            if task["last_error_round"] != task["repair_rounds"]:
                return self._result(task, "NO_FAILED_ROUND")
            if task["repair_rounds"] >= json.loads(task["limits_json"])["maxRepairRounds"]:
                self._stop(db, task, "REPAIR_LIMIT")
                return self._result(task, "REPAIR_LIMIT")
            db.execute("UPDATE tasks SET repair_rounds = repair_rounds + 1, status = 'generating' WHERE id = ?", (task_id,))
            task.update(repair_rounds=task["repair_rounds"] + 1, status="generating")
            self._event(db, task, "REPAIR_STARTED", repairRound=task["repair_rounds"])
            return self._result(task)

    def reserve_model_call(self, task_id: str, upper_cost_micros: int, *,
                           graph_round: int | None = None, request_sha256: str | None = None) -> dict[str, Any]:
        """Reserve an enforced provider upper bound BEFORE dispatch, not an estimate."""
        need(integer(upper_cost_micros, 1, 10**12), "INVALID_COST")
        with self._transaction() as db:
            task = self._task(db, task_id)
            error = self._guard(db, task)
            if error:
                return self._result(task, error)
            if task["last_error_round"] == task["repair_rounds"]:
                return self._result(task, "REPAIR_REQUIRED")
            if graph_round is not None:
                need(task["orchestration"] == "langgraph" and task["repair_rounds"] == graph_round
                     and request_sha256 is not None,
                     "GENERATION_WORKFLOW_CONFLICT")
                existing = db.execute("SELECT call_id FROM graph_model_steps WHERE task_id = ? AND repair_round = ?",
                                      (task_id, graph_round)).fetchone()
                if existing is not None:
                    return self._result(task, callId=existing[0])
            if task["model_calls"] >= MODEL_CALLS:
                self._stop(db, task, "MODEL_CALL_LIMIT")
                return self._result(task, "MODEL_CALL_LIMIT")
            if task["spent_micros"] + task["reserved_micros"] + upper_cost_micros > json.loads(task["limits_json"])["maxCostMicros"]:
                self._stop(db, task, "COST_LIMIT")
                return self._result(task, "COST_LIMIT")
            project_budget = db.execute("""SELECT p.max_cost_micros,
                COALESCE(SUM(t.spent_micros), 0), COALESCE(SUM(t.reserved_micros), 0)
                FROM project_model_budgets p LEFT JOIN tasks t ON t.project_id = p.project_id
                WHERE p.project_id = ? GROUP BY p.project_id""", (task["project_id"],)).fetchone()
            need(project_budget is not None, "PROJECT_BUDGET_MISSING")
            if project_budget[1] + project_budget[2] + upper_cost_micros > project_budget[0]:
                self._stop(db, task, "PROJECT_COST_LIMIT")
                return self._result(task, "PROJECT_COST_LIMIT")
            call_id = "call-" + uuid.uuid4().hex
            request_id = call_id.removeprefix("call-")
            db.execute("INSERT INTO model_calls(id, task_id, reserved, request_id) VALUES (?, ?, ?, ?)",
                       (call_id, task_id, upper_cost_micros, request_id))
            if graph_round is not None:
                db.execute("INSERT INTO graph_model_steps(task_id, repair_round, call_id, request_sha256) VALUES (?, ?, ?, ?)",
                           (task_id, graph_round, call_id, request_sha256))
            db.execute("UPDATE tasks SET reserved_micros = reserved_micros + ?, model_calls = model_calls + 1 WHERE id = ?",
                       (upper_cost_micros, task_id))
            self._event(db, task, "MODEL_COST_RESERVED", callId=call_id, upperCostMicros=upper_cost_micros)
            return self._result(task, callId=call_id)

    def graph_model_step(self, task_id: str, repair_round: int) -> dict[str, Any] | None:
        with self._transaction() as db:
            row = db.execute("""SELECT s.*, c.status FROM graph_model_steps s
                JOIN model_calls c ON c.id = s.call_id WHERE s.task_id = ? AND s.repair_round = ?""",
                             (task_id, repair_round)).fetchone()
            return dict(row) if row is not None else None

    def dispatch_graph_call(self, task_id: str, call_id: str, *, request_sha256: str | None = None) -> dict[str, Any]:
        with self._transaction() as db:
            task = self._task(db, task_id)
            call = db.execute("""SELECT c.status, c.reserved, s.request_sha256 FROM model_calls c
                JOIN graph_model_steps s ON s.call_id = c.id WHERE c.id = ? AND c.task_id = ?""",
                              (call_id, task_id)).fetchone()
            need(call is not None and call["status"] == "reserved", "CALL_ALREADY_DISPATCHED")
            error = self._guard(db, task)
            if not error and request_sha256 != call["request_sha256"]:
                error = "MODEL_RESERVATION_CONFIG_CHANGED"
                self._stop(db, task, error)
            if error:
                db.execute("UPDATE model_calls SET status = 'abandoned' WHERE id = ?", (call_id,))
                db.execute("UPDATE tasks SET reserved_micros = reserved_micros - ? WHERE id = ?",
                           (call["reserved"], task_id))
                self._event(db, task, "MODEL_RESERVATION_RELEASED", callId=call_id)
                return self._result(task, error)
            db.execute("UPDATE model_calls SET status = 'dispatched' WHERE id = ?", (call_id,))
            self._event(db, task, "MODEL_CALL_DISPATCHED", callId=call_id)
            return self._result(task)

    def settle_model_call(self, task_id: str, call_id: str, actual_cost_micros: int, *,
                          candidate_json: str | None = None, error_code: str | None = None) -> dict[str, Any]:
        # Late accounting must be retained after cancellation; it cannot resume work.
        need(integer(actual_cost_micros, 0, 10**12), "INVALID_COST")
        with self._transaction() as db:
            task = self._task(db, task_id)
            call = db.execute("SELECT * FROM model_calls WHERE id = ? AND task_id = ?", (call_id, task_id)).fetchone()
            need(call is not None, "CALL_NOT_FOUND")
            if call["actual"] is not None:
                need(call["actual"] == actual_cost_micros, "CALL_ALREADY_SETTLED")
                return self._result(task)
            db.execute("UPDATE model_calls SET actual = ?, status = 'settled' WHERE id = ?", (actual_cost_micros, call_id))
            db.execute("UPDATE graph_model_steps SET candidate_json = ?, error_code = ? WHERE call_id = ?",
                       (candidate_json if task["status"] in ACTIVE else None, error_code, call_id))
            db.execute("UPDATE tasks SET reserved_micros = reserved_micros - ?, spent_micros = spent_micros + ? WHERE id = ?",
                       (call["reserved"], actual_cost_micros, task_id))
            self._event(db, task, "MODEL_COST_SETTLED", callId=call_id, actualCostMicros=actual_cost_micros)
            task = self._task(db, task_id)
            if actual_cost_micros > call["reserved"]:
                self._event(db, task, "COST_BOUND_BREACH", callId=call_id)
                self._stop(db, task, "COST_BOUND_BREACH")
            self._guard(db, task)
            return self._result(task)

    def mark_model_call_uncertain(self, task_id: str, call_id: str, code: str) -> dict[str, Any]:
        """Keep an unresolved reservation and permanently prevent automatic replay."""
        need(isinstance(code, str) and CODE.fullmatch(code), "INVALID_FAILURE")
        with self._transaction() as db:
            task = self._task(db, task_id)
            call = db.execute("SELECT status FROM model_calls WHERE id = ? AND task_id = ?",
                              (call_id, task_id)).fetchone()
            need(call is not None, "CALL_NOT_FOUND")
            if call[0] == "settled":
                return self._result(task, "CALL_ALREADY_SETTLED")
            if call[0] != "uncertain":
                self._mark_model_call_uncertain(db, task, call_id, code)
            return self._result(task)

    def _mark_model_call_uncertain(self, db, task, call_id, code):
        db.execute("UPDATE model_calls SET status = 'uncertain' WHERE id = ?", (call_id,))
        self._event(db, task, "MODEL_CALL_UNCERTAIN", callId=call_id, errorCode=code)
        self._stop(db, task, code)

    def apply_patch_batch(self, task_id: str, patches: list[dict[str, Any]], *, call_id: str | None = None) -> dict[str, Any]:
        """Apply a coordinator-validated patch set as one workspace revision."""
        need(isinstance(patches, list) and 1 <= len(patches) <= FILE_COUNT, "INVALID_PATCH_SET")
        with self._transaction() as db:
            task = self._task(db, task_id)
            error = self._guard(db, task)
            if error:
                return self._result(task, error)
            need(task["status"] == "generating", "TASK_NOT_RUNNING")
            need(task["last_error_round"] != task["repair_rounds"], "REPAIR_REQUIRED")
            base = self.workspaces / task_id
            current = self._inventory(task)
            seen: set[str] = set()
            prepared = []
            total = sum(current.values())
            for patch in patches:
                need(isinstance(patch, dict) and set(patch) == {"path", "expectedSha256", "content"},
                     "INVALID_PATCH_SET")
                relative = patch["path"]
                need(relative not in seen, "INVALID_PATCH_SET")
                seen.add(relative)
                path = self._path(task, relative)
                content_value = patch["content"]
                need(isinstance(content_value, str), "INVALID_PATCH_SET")
                try:
                    content = content_value.encode("utf-8")
                except UnicodeError:
                    raise TaskError("INVALID_PATCH_SET") from None
                need(len(content) <= FILE_BYTES, "FILE_LIMIT")
                expected = patch["expectedSha256"]
                need(expected is None or (isinstance(expected, str) and re.fullmatch(r"[0-9a-f]{64}", expected)),
                     "INVALID_PATCH_SET")
                before = path.read_bytes() if path.is_file() else None
                need((before is None and expected is None)
                     or (before is not None and expected == digest(before)), "PATCH_CONFLICT")
                total += len(content) - (len(before) if before is not None else 0)
                prepared.append((relative, path, before, content, expected))
            need(len(current) + sum(item[0] not in current for item in prepared) <= FILE_COUNT
                 and total <= WORKSPACE_BYTES, "WORKSPACE_LIMIT")

            staged: list[tuple[Path, Path]] = []
            replaced: list[tuple[Path, bytes | None]] = []
            try:
                for relative, path, before, content, _ in prepared:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    fd, temporary = tempfile.mkstemp(prefix=".revision-", dir=path.parent)
                    temporary_path = Path(temporary)
                    staged.append((temporary_path, path))
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(content)
                        stream.flush()
                        os.fsync(stream.fileno())
                for (temporary, path), (_, _, before, _, _) in zip(staged, prepared):
                    need(self.clock() < task["deadline"], "TIME_LIMIT")
                    os.replace(temporary, path)
                    replaced.append((path, before))
            except BaseException:
                for path, before in reversed(replaced):
                    if before is None:
                        path.unlink(missing_ok=True)
                    else:
                        fd, rollback = tempfile.mkstemp(prefix=".rollback-", dir=path.parent)
                        with os.fdopen(fd, "wb") as stream:
                            stream.write(before)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(rollback, path)
                raise
            finally:
                for temporary, _ in staged:
                    temporary.unlink(missing_ok=True)

            try:
                for relative, _, before, content, expected in prepared:
                    after_sha256 = digest(content)
                    db.execute("""INSERT INTO patches(task_id, path, before_sha256, after_sha256,
                               before_content, after_content) VALUES (?, ?, ?, ?, ?, ?)""",
                               (task_id, relative, expected, after_sha256, before, content))
                    self._event(db, task, "FILE_PATCHED", path=relative, beforeSha256=expected,
                                sha256=after_sha256, sizeBytes=len(content))
                if call_id is not None:
                    changed = db.execute("""UPDATE graph_model_steps SET candidate_json = NULL
                        WHERE task_id = ? AND repair_round = ? AND call_id = ? AND candidate_json IS NOT NULL""",
                                         (task_id, task["repair_rounds"], call_id))
                    need(changed.rowcount == 1, "PATCH_CALL_MISMATCH")
                self._event(db, task, "PATCH_REVISION_COMMITTED", patchCount=len(prepared),
                            repairRound=task["repair_rounds"], **({"callId": call_id} if call_id else {}))
            except BaseException:
                for path, before in reversed(replaced):
                    if before is None:
                        path.unlink(missing_ok=True)
                    else:
                        fd, rollback = tempfile.mkstemp(prefix=".rollback-", dir=path.parent)
                        with os.fdopen(fd, "wb") as stream:
                            stream.write(before)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(rollback, path)
                raise
            return self._result(task, patchCount=len(prepared), patches=[
                {"path": relative, "beforeSha256": expected, "afterSha256": digest(content)}
                for relative, _, _, content, expected in prepared])

    def _path(self, task: dict[str, Any], relative: Any) -> Path:
        need(isinstance(relative, str) and 0 < len(relative) <= 192, "WORKSPACE_ESCAPE")
        parts = relative.split("/")
        need(len(parts) <= 8 and all(PART.fullmatch(p) and p not in {".", ".."}
                                    and not p.endswith(".") and not RESERVED.fullmatch(p) for p in parts), "WORKSPACE_ESCAPE")
        base = self.workspaces / task["id"]
        path = base.joinpath(*parts)
        no_links(path)
        need(path.resolve().is_relative_to(base.resolve()), "WORKSPACE_ESCAPE")
        return path

    def _inventory(self, task: dict[str, Any]) -> dict[str, int]:
        base = self.workspaces / task["id"]
        no_links(base)
        need(base.is_dir(), "WORKSPACE_UNSAFE")
        files: dict[str, int] = {}
        directories = 0
        for parent, dirs, names in os.walk(base, followlinks=False):
            directories += len(dirs)
            need(directories <= FILE_COUNT * 8, "WORKSPACE_LIMIT")
            for name in dirs + names:
                self._path(task, (Path(parent) / name).relative_to(base).as_posix())
            for name in names:
                path = Path(parent) / name
                need(path.is_file(), "WORKSPACE_UNSAFE")
                size = path.stat().st_size
                need(size <= FILE_BYTES, "FILE_LIMIT")
                files[path.relative_to(base).as_posix()] = size
                need(len(files) <= FILE_COUNT and sum(files.values()) <= WORKSPACE_BYTES, "WORKSPACE_LIMIT")
        return files

    @staticmethod
    def _params(params: dict[str, Any], keys: set[str]) -> None:
        need(set(params) == keys, "INVALID_TOOL_INPUT")

    def _dispatch(self, db: sqlite3.Connection, task: dict[str, Any], name: str,
                  params: dict[str, Any]) -> dict[str, Any]:
        if name == "read_spec":
            self._params(params, set())
            return {"spec": json.loads(task["spec_json"])}
        if name == "run_tests":
            self._params(params, {"suite"})
            need(params["suite"] == "spec", "TOOL_NOT_ALLOWED")
            validate_spec(json.loads(task["spec_json"]), require_confirmable=True)
            files = self._inventory(task)
            return {"suite": "spec", "passed": True, "checks": ["confirmed_spec", "workspace_limits"],
                    "fileCount": len(files), "executedGeneratedCode": False}
        if name in {"read_file", "validate_spec"}:
            self._params(params, {"path"})
            path = self._path(task, params["path"])
            self._inventory(task)
            need(path.is_file(), "FILE_NOT_FOUND")
            with path.open("rb") as stream:
                content = stream.read(FILE_BYTES + 1)
            need(len(content) <= FILE_BYTES, "FILE_LIMIT")
            text = content.decode("utf-8")
            if name == "read_file":
                return {"content": text, "sha256": digest(content)}
            validate_spec(json.loads(text), require_confirmable=True)
            return {"valid": True, "deliverable": False}
        self._params(params, {"path", "expectedSha256", "content"})
        path = self._path(task, params["path"])
        files = self._inventory(task)
        need(isinstance(params["content"], str), "INVALID_TOOL_INPUT")
        content = params["content"].encode("utf-8")
        need(len(content) <= FILE_BYTES, "FILE_LIMIT")
        expected = params["expectedSha256"]
        need(expected is None or (isinstance(expected, str) and re.fullmatch(r"[0-9a-f]{64}", expected)), "INVALID_TOOL_INPUT")
        before = None
        if path.exists():
            need(path.is_file(), "INVALID_FILE")
            before = path.read_bytes()
            need(expected is not None and digest(before) == expected, "PATCH_CONFLICT")
        else:
            need(expected is None, "PATCH_CONFLICT")
        count = len(files) + (params["path"] not in files)
        size = sum(files.values()) - files.get(params["path"], 0) + len(content)
        need(count <= FILE_COUNT and size <= WORKSPACE_BYTES, "WORKSPACE_LIMIT")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".patch-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            need(self.clock() < task["deadline"], "TIME_LIMIT")
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        db.execute("""INSERT INTO patches(task_id, path, before_sha256, after_sha256, before_content, after_content)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                   (task["id"], params["path"], expected, digest(content), before, content))
        self._event(db, task, "FILE_PATCHED", path=params["path"], beforeSha256=expected,
                    sha256=digest(content), sizeBytes=len(content))
        return {"sha256": digest(content), "sizeBytes": len(content)}

    def tool(self, task_id: str, name: str, params: dict[str, Any], *,
             request_task_id: str | None = None) -> dict[str, Any]:
        """task_id comes from coordinator context, never from the agent payload.

        If a protocol includes an agent-supplied task ID, pass it separately as
        request_task_id; mismatches stop the bound task before accessing files.
        """
        with self._transaction() as db:
            task = self._task(db, task_id)
            error = self._guard(db, task)
            if error:
                return self._result(task, error)
            if task["last_error_round"] == task["repair_rounds"]:
                return self._result(task, "REPAIR_REQUIRED")
            try:
                need(request_task_id is None or request_task_id == task_id, "TASK_ID_MISMATCH")
                need(task["tool_calls"] < json.loads(task["limits_json"])["maxToolCalls"], "TOOL_LIMIT")
                db.execute("UPDATE tasks SET tool_calls = tool_calls + 1 WHERE id = ?", (task_id,))
                need(isinstance(name, str) and name in TOOLS, "TOOL_NOT_ALLOWED")
                need(isinstance(params, dict) and len(encoded(params)) <= INPUT_BYTES, "INVALID_TOOL_INPUT")
                result = self._dispatch(db, task, name, params)
                self._event(db, task, "TOOL_SUCCEEDED", tool=name)
                error = self._guard(db, task)
                return self._result(task, error, **({} if error else {"result": result}))
            except (TaskError, SpecError, ValueError, TypeError, OSError, RecursionError) as exc:
                code = exc.code if isinstance(exc, TaskError) else "INVALID_TOOL_INPUT"
                # Never log raw requests, file contents, model responses or exception strings.
                self._event(db, task, "TOOL_REJECTED", tool=name if isinstance(name, str) and name in TOOLS else "unknown", errorCode=code)
                if code in SECURITY_ERRORS | {"FILE_LIMIT", "WORKSPACE_LIMIT", "TOOL_LIMIT", "TIME_LIMIT"}:
                    self._stop(db, task, code)
                return self._result(task, code)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", type=Path, default=DEFAULT_STORE)
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create")
    create.add_argument("spec", type=Path)
    create.add_argument("--max-cost-micros", type=int, required=True)
    create.add_argument("--max-duration-seconds", type=int, default=600)
    create.add_argument("--max-repair-rounds", type=int, default=3)
    for command in ("show", "cancel", "repair", "retry-build"):
        sub.add_parser(command).add_argument("task_id")
    transition = sub.add_parser("transition")
    transition.add_argument("task_id")
    transition.add_argument("target", choices=["generating", "validating", "failed"])
    tool = sub.add_parser("tool")
    tool.add_argument("task_id")
    tool.add_argument("name")
    tool.add_argument("params", help="JSON object; no executable expressions")
    failure = sub.add_parser("failure")
    failure.add_argument("task_id")
    failure.add_argument("stage", choices=sorted(ACTIVE))
    failure.add_argument("code")
    failure.add_argument("--path")
    failure.add_argument("--check")
    sub.add_parser("sweep")
    sub.add_parser("recover")
    args = parser.parse_args()
    try:
        store = TaskStore(args.store)
        if args.command == "create":
            need(args.spec.stat().st_size <= FILE_BYTES, "SPEC_TOO_LARGE")
            result = store.create(json.loads(args.spec.read_text(encoding="utf-8")),
                                  max_cost_micros=args.max_cost_micros, max_duration_seconds=args.max_duration_seconds,
                                  max_repair_rounds=args.max_repair_rounds)
        elif args.command == "show":
            result = store.inspect(args.task_id)
        elif args.command == "retry-build":
            result = store.retry_build(args.task_id)
        elif args.command == "transition":
            result = store.transition(args.task_id, args.target)
        elif args.command == "tool":
            need(len(args.params.encode("utf-8")) <= INPUT_BYTES, "INVALID_TOOL_INPUT")
            result = store.tool(args.task_id, args.name, json.loads(args.params))
        elif args.command == "failure":
            result = store.record_failure(args.task_id, args.stage, args.code, path=args.path, check=args.check)
        elif args.command in {"sweep", "recover"}:
            result = {"tasks": store.sweep(recover=args.command == "recover"), "deliverable": False}
        else:
            result = getattr(store, "begin_repair" if args.command == "repair" else "cancel")(args.task_id)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok", True) else 2
    except (TaskError, ValueError, OSError, sqlite3.Error, RecursionError) as exc:
        print(json.dumps({"ok": False, "code": exc.code if isinstance(exc, TaskError) else "INPUT_OR_STORE_ERROR",
                          "deliverable": False}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
