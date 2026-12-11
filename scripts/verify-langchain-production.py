"""Exercise production graph routing, recovery and ownership with synthetic data."""

import json
import os
import runpy
import sqlite3
import subprocess
import sys
import threading
import unittest
from contextlib import closing, redirect_stdout
from datetime import timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from langgraph.checkpoint.sqlite import SqliteSaver

import plugin_generation
from model_boundary import MAX_PROJECT_BUDGET, MOCK_MODEL, Config, MockProvider
from plugin_delivery import publish_candidate
from plugin_generation import GenerationPipeline, SandboxConfig
from plugin_repair import RepairCoordinator
from task_runtime import TaskStore, digest, encoded


SCRIPTS = Path(__file__).resolve().parent
D2 = runpy.run_path(str(SCRIPTS / "verify-stage-d2.py"))
C6 = runpy.run_path(str(SCRIPTS / "verify-stage-c6.py"))
SANDBOX = SandboxConfig(Path("qemu.exe"), Path("image"), "0" * 64, "0" * 64)
FINGERPRINT = "a" * 64
EXIT_AFTER_COMMIT = 73


class CountedProvider(MockProvider):
    def __init__(self, store):
        self.log = store.root / "observed-dispatches.txt"

    def invoke(self, request, stop):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(f"{request.request_id.hex}\n")
        return super().invoke(request, stop)


def run(store, task_id, *, fault=None, failed_builds=0, provider=None):
    def publish(request):
        result = publish_candidate(store, request, lambda *_: D2["NOW"] + timedelta(days=2),
                                   clock=lambda: D2["NOW"])
        if fault == "publish":
            os._exit(EXIT_AFTER_COMMIT)
        return result

    def isolate(config, profile, files, **kwargs):
        nonlocal failed_builds
        if profile == "build" and failed_builds > 0:
            failed_builds -= 1
            return C6["BUILD_FAILURE"]
        return D2["pass_isolation"](config, profile, files, **kwargs)

    if fault in {"reserve", "dispatch", "settle", "patch", "build"}:
        method = {"reserve": "reserve_model_call", "dispatch": "dispatch_graph_call",
                  "settle": "settle_model_call", "patch": "apply_patch_batch", "build": "save_build"}[fault]
        operation = getattr(store, method)

        def stop_after_operation(*args, **kwargs):
            result = operation(*args, **kwargs)
            os._exit(EXIT_AFTER_COMMIT)

        setattr(store, method, stop_after_operation)

    with patch("plugin_generation.run_isolated", side_effect=isolate):
        return RepairCoordinator(store, Config("mock", MOCK_MODEL, MAX_PROJECT_BUDGET),
                                 provider or CountedProvider(store), GenerationPipeline(store, SANDBOX)).run(
            task_id, fingerprint=FINGERPRINT, publish_delivery=publish)


class ProductionGraphTests(unittest.TestCase):
    def make_task(self, *, generic=True, target=True, max_cost=100_000):
        directory = TemporaryDirectory(prefix="langgraph-production-")
        self.addCleanup(directory.cleanup)
        store = TaskStore(Path(directory.name) / "tasks")
        spec = {**D2["SPEC"], "status": "confirmed"}
        if generic:
            spec["goal"] += " (synthetic production graph fixture)"
        event_id = str(uuid4())
        delivery = {"requestId": str(uuid4()), "sourceFingerprint": FINGERPRINT,
                    "deviceId": D2["DEVICE"], "credentialId": D2["CREDENTIAL"]} if target else None
        params = {"confirmation_event_id": event_id, "expected_sha256": digest(encoded(spec)),
                  "max_cost_micros": max_cost, "delivery_target": delivery}
        first = store.bind_confirmed_spec(spec, **params)
        duplicate = store.bind_confirmed_spec(spec, **params)
        self.assertEqual(first["taskId"], duplicate["taskId"])
        self.assertEqual("langgraph", duplicate["orchestration"])
        self.assertEqual("production-v1", duplicate["graphVersion"])
        return store, first["taskId"]

    def crash(self, store, task_id, fault):
        result = subprocess.run([sys.executable, __file__, "--crash", str(store.root), task_id, fault],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(EXIT_AFTER_COMMIT, result.returncode, result.stderr)

    def offered(self, store):
        with closing(sqlite3.connect(store.database)) as db:
            return db.execute("SELECT request_id, receipt_json FROM candidate_deliveries").fetchall()

    def dispatches(self, store):
        path = store.root / "observed-dispatches.txt"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def test_legacy_handoff_retains_cost_and_publishes_original_snapshot_once(self):
        for stage in ("ready", "running", "built", "published"):
            with self.subTest(stage=stage):
                store, task_id = self.make_task(generic=False)
                if stage == "running":
                    self.assertTrue(store.claim_build(task_id)["ok"])
                    reserved = store.reserve_model_call(task_id, 1000)["callId"]
                if stage == "built":
                    with patch("plugin_generation.run_isolated", side_effect=D2["pass_isolation"]):
                        self.assertTrue(GenerationPipeline(store, SANDBOX).run(task_id)["ok"])
                if stage == "published":
                    self.assertTrue(run(store, task_id)["ok"])
                with store._transaction() as db:
                    db.execute("UPDATE tasks SET orchestration = 'legacy', graph_version = NULL")
                    request_id, = db.execute("SELECT request_id FROM automatic_delivery_targets").fetchone()

                for _ in range(2):
                    store = TaskStore(store.root)
                    store.handoff_production()
                    report = run(store, task_id)
                    state = store.inspect(task_id)
                    self.assertEqual([], self.dispatches(store))
                    if stage == "running":
                        self.assertEqual("MODEL_USAGE_UNCERTAIN", report["code"])
                        self.assertEqual("legacy", state["orchestration"])
                        self.assertEqual(1000, state["reservedMicros"])
                        self.assertEqual([(reserved, "uncertain")],
                                         [(call["id"], call["status"]) for call in state["modelCalls"]])
                        self.assertEqual(1, sum(event["code"] == "MODEL_CALL_UNCERTAIN"
                                                for event in state["events"]))
                        self.assertEqual([], self.offered(store))
                    else:
                        self.assertTrue(report["ok"], report)
                        self.assertEqual("legacy" if stage == "published" else "langgraph", state["orchestration"])
                        self.assertEqual(1, len(state["builds"]))
                        self.assertEqual([request_id], [row[0] for row in self.offered(store)])

    def test_restarts_before_and_after_business_commits(self):
        for window in ("reserve", "settle", "patch", "build", "publish"):
            with self.subTest(window=window):
                store, task_id = self.make_task()
                self.crash(store, task_id, window)
                recovered = TaskStore(store.root)
                recovered.sweep(recover=True)
                report = run(recovered, task_id)
                self.assertTrue(report["ok"], report)
                state = recovered.inspect(task_id)
                self.assertEqual(len(state["builds"]), 1)
                self.assertEqual([state["modelCalls"][0]["request_id"]], self.dispatches(store))
                self.assertEqual(0, state["reservedMicros"])
                self.assertEqual(1, sum(event["code"] == "MODEL_COST_SETTLED" for event in state["events"]))
                revisions = [event["details"] for event in state["events"] if event["code"] == "PATCH_REVISION_COMMITTED"]
                self.assertEqual([state["modelCalls"][0]["id"]], [item["callId"] for item in revisions])
                receipts = self.offered(store)
                self.assertEqual(1, len(receipts))
                self.assertEqual(report, run(recovered, task_id))
                self.assertEqual(receipts, self.offered(store))

    def test_dispatch_marker_without_receipt_never_dispatches_again(self):
        store, task_id = self.make_task()
        self.crash(store, task_id, "dispatch")
        for _ in range(2):
            report = run(TaskStore(store.root), task_id)
            self.assertEqual("MODEL_USAGE_UNCERTAIN", report["code"])
        state = store.inspect(task_id)
        self.assertEqual("uncertain", state["modelCalls"][0]["status"])
        self.assertGreater(state["reservedMicros"], 0)
        self.assertEqual([], self.dispatches(store))
        self.assertEqual([], self.offered(store))

    def test_repairs_one_failed_build_then_publishes(self):
        store, task_id = self.make_task()
        report = run(store, task_id, failed_builds=1)
        self.assertTrue(report["ok"], report)
        task = store.inspect(task_id)
        self.assertEqual(1, task["repairRounds"])
        self.assertEqual(["ISOLATION_WORKLOAD_FAILED", "OK"],
                         [item.get("code", "OK") for item in task["builds"]])
        self.assertEqual(2, len(self.dispatches(store)))
        self.assertEqual(1, len(self.offered(store)))

    def test_template_budget_stop_and_explicit_rebuild(self):
        store, task_id = self.make_task(generic=False, target=False)
        self.assertTrue(run(store, task_id)["ok"])
        self.assertEqual([], self.dispatches(store))
        self.assertEqual([], self.offered(store))
        store, task_id = self.make_task(max_cost=1)
        self.assertEqual("COST_LIMIT", run(store, task_id)["code"])
        self.assertEqual([], self.dispatches(store))
        store, task_id = self.make_task()
        self.assertEqual("REPEATED_ERROR", run(store, task_id, failed_builds=2)["code"])
        self.assertEqual([], self.offered(store))
        successor = store.retry_build(task_id)["taskId"]
        self.assertEqual("production-v1", store.inspect(successor)["graphVersion"])
        self.assertTrue(run(store, successor)["ok"])
        self.assertEqual(1, len(self.offered(store)))

    def test_competing_operator_cannot_take_over_in_flight_task(self):
        store, task_id = self.make_task()
        started, release = threading.Event(), threading.Event()
        reports = []

        class WaitingProvider(CountedProvider):
            def invoke(self, request, stop):
                started.set()
                if not release.wait(15):
                    raise TimeoutError()
                return super().invoke(request, stop)

        worker = threading.Thread(target=lambda: reports.append(run(store, task_id, provider=WaitingProvider(store))))
        worker.start()
        try:
            self.assertTrue(started.wait(15))
            process = subprocess.run([sys.executable, __file__, "--contend", str(store.root), task_id],
                                     capture_output=True, text=True, timeout=15)
            self.assertEqual(0, process.returncode, process.stderr)
        finally:
            release.set()
            worker.join(20)
        self.assertTrue(reports[0]["ok"], reports)
        self.assertEqual(1, len(self.dispatches(store)))
        self.assertEqual(1, len(self.offered(store)))

    def test_cli_builds_unbound_template_with_reference_only_checkpoints(self):
        store, _ = self.make_task(generic=False, target=False)
        spec = {**D2["SPEC"], "status": "confirmed"}
        task_id = store.create(spec, max_cost_micros=100_000)["taskId"]
        output = StringIO()
        args = ["plugin_generation.py", "--store", str(store.root), "run", task_id,
                "--qemu", "qemu.exe", "--image", "image"]
        with (patch.object(sys, "argv", args), patch.object(SandboxConfig, "load", return_value=SANDBOX),
              patch("plugin_generation.run_isolated", side_effect=D2["pass_isolation"]), redirect_stdout(output)):
            self.assertEqual(0, plugin_generation.main())
        report = json.loads(output.getvalue())
        self.assertTrue((store.root / report["artifact"]["path"]).is_file())
        self.assertEqual("langgraph", store.inspect(task_id)["orchestration"])
        with closing(sqlite3.connect(store.root / "production-checkpoints.sqlite3")) as db:
            history = list(SqliteSaver(db).list({"configurable": {"thread_id": task_id}}))
        self.assertTrue(history)
        for record in history:
            channels = record.checkpoint["channel_values"]
            self.assertLess(len(repr(channels)), 512)
            self.assertNotIn(spec["goal"], repr(channels))
            self.assertTrue(all(key in {"task_id", "next_step", "repair_round", "__start__"}
                                or key.startswith("branch:to:") for key in channels), channels)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--crash":
        run(TaskStore(Path(sys.argv[2])), sys.argv[3], fault=sys.argv[4])
    elif len(sys.argv) > 1 and sys.argv[1] == "--contend":
        result = run(TaskStore(Path(sys.argv[2])), sys.argv[3])
        assert result["code"] == "BUILD_IN_PROGRESS", result
    else:
        unittest.main()
