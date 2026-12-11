"""Durable routing for one confirmed production task and its automatic offer."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing, contextmanager
from typing import TypedDict

from plugin_delivery import DeliveryError
from plugin_generation import GenerationError, _template_id
from task_runtime import ACTIVE, GENERATION_GRAPH_VERSION, TERMINAL, TaskError, no_links
from workflows.patch import PatchWorkflowError


class ProductionState(TypedDict, total=False):
    task_id: str
    next_step: str
    repair_round: int


@contextmanager
def task_execution(store, task_id):
    """Hold a per-task OS lock across SQLite commits and external calls."""
    store.inspect(task_id)
    directory = store.root / "production-locks"
    no_links(directory)
    directory.mkdir(exist_ok=True)
    path = directory / (task_id + ".lock")
    no_links(path)
    with path.open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            # Closing the handle releases the lock, including after process death.
            yield True


def _round_event(task, code, repair_round=None):
    if repair_round is None:
        repair_round = task["repairRounds"]
    return next((event["details"] for event in reversed(task["events"])
                 if event["code"] == code and event["details"].get("repairRound") == repair_round), None)


class ProductionGraph:
    def __init__(self, store, coordinator=None, *, fingerprint=None, publish_delivery=None):
        self.store = store
        self.coordinator = coordinator
        self.fingerprint = fingerprint
        self.publish_delivery = publish_delivery

    def run(self, task_id):
        try:
            from langgraph.checkpoint.sqlite import SqliteSaver
            from langgraph.graph import END, START, StateGraph
            from langsmith import tracing_context
        except ImportError as error:
            raise PatchWorkflowError("GENERATION_WORKFLOW_DEPENDENCY_MISSING") from error

        with task_execution(self.store, task_id) as acquired:
            if not acquired:
                return {"ok": False, "taskId": task_id, "code": "BUILD_IN_PROGRESS", "deliverable": False}
            task = self.store.inspect(task_id)
            if task["orchestration"] != "langgraph":
                self.store.handoff_production(task_id)
                task = self.store.inspect(task_id)
                if task["orchestration"] != "langgraph" and task["status"] in TERMINAL:
                    return self._result(task_id)
            if task["graphVersion"] != GENERATION_GRAPH_VERSION:
                raise TaskError("GENERATION_GRAPH_VERSION_UNAVAILABLE")
            step = self.store.graph_model_step(task_id, task["repairRounds"])
            if step is not None and step["status"] == "dispatched":
                self.store.mark_model_call_uncertain(task_id, step["call_id"], "MODEL_USAGE_UNCERTAIN")
            if step is not None and step["status"] == "reserved" and task["status"] in TERMINAL:
                self.store.dispatch_graph_call(task_id, step["call_id"])

            path = self.store.root / "production-checkpoints.sqlite3"
            no_links(path)
            with closing(sqlite3.connect(path, timeout=10, check_same_thread=False)) as db:
                saver = SqliteSaver(db)
                saver.setup()
                graph = StateGraph(ProductionState)
                nodes = {"route": self._route, "prepare": self._prepare, "patch": self._patch,
                         "verify": self._verify, "repair": self._repair, "publish": self._publish}
                for name, node in nodes.items():
                    graph.add_node(name, node)
                graph.add_edge(START, "route")
                graph.add_conditional_edges("route", lambda state: state["next_step"], {
                    **{name: name for name in nodes if name != "route"}, "done": END,
                })
                for name in ("prepare", "patch", "verify", "repair"):
                    graph.add_edge(name, "route")
                graph.add_edge("publish", END)
                app = graph.compile(checkpointer=saver)
                config = {"configurable": {"thread_id": task_id}, "recursion_limit": 48}
                with tracing_context(enabled=False, parent=False):
                    resume = app.get_state(config).next
                    app.invoke(None if resume else {"task_id": task_id}, config, durability="sync")
            return self._result(task_id)

    def _route(self, state):
        task = self.store.inspect(state["task_id"])
        repair_round = task["repairRounds"]
        if task["status"] == "built":
            step = "publish"
        elif task["status"] in TERMINAL:
            step = "done"
        elif _round_event(task, "ROUND_FAILED") is not None:
            step = "repair"
        elif task["status"] == "validating" or _round_event(task, "PATCH_REVISION_COMMITTED") is not None:
            step = "verify"
        elif repair_round > 0:
            step = "patch"
        else:
            seeded = _round_event(task, "WORKSPACE_SEEDED")
            step = "prepare" if seeded is None else "patch" if seeded["requiresPatch"] else "verify"
        return {"next_step": step, "repair_round": repair_round}

    def _prepare(self, state):
        task_id = state["task_id"]
        task = self.store.inspect(task_id)
        if task["status"] in TERMINAL or _round_event(task, "WORKSPACE_SEEDED") is not None:
            return {}
        pipeline = self.coordinator.pipeline
        try:
            pipeline._unwrap(self.store.claim_build(task_id, graph=True))
            spec = pipeline._unwrap(self.store.tool(task_id, "read_spec", {}))["result"]["spec"]
            pipeline.seed(task_id, spec, resume=True)
            with self.store._transaction() as db:
                task = self.store._task(db, task_id)
                self.store._event(db, task, "WORKSPACE_SEEDED", repairRound=0,
                                  requiresPatch=_template_id(spec) == "generic")
        except (GenerationError, TaskError, OSError, ValueError) as error:
            self._fail(task_id, {"code": getattr(error, "code", "WORKSPACE_PREPARE_FAILED")}, stop=True)
        return {}

    def _patch(self, state):
        task_id = state["task_id"]
        repair_round = state["repair_round"]
        task = self.store.inspect(task_id)
        if task["status"] not in ACTIVE or _round_event(task, "PATCH_REVISION_COMMITTED") is not None:
            return {}
        if _round_event(task, "ROUND_FAILED") is not None:
            return {}
        failure = {"stage": "generating", "code": "INITIAL_GENERATION", "path": None, "check": None}
        if repair_round:
            previous = _round_event(task, "ROUND_FAILED", repair_round - 1)
            failure = {"stage": previous["failureStage"], "code": previous["errorCode"],
                       "path": previous["path"], "check": previous["check"]}
        step = self.store.graph_model_step(task_id, repair_round)
        if step is not None and step["status"] == "settled":
            response = {"ok": step["candidate_json"] is not None, "content": step["candidate_json"],
                        "callId": step["call_id"], "code": step["error_code"] or "MODEL_RESULT_UNAVAILABLE"}
        else:
            response = self.coordinator._request_patch(task_id, failure, graph_round=repair_round)
        if response["ok"]:
            response = self.coordinator.patch_coordinator.apply(task_id, response["content"], call_id=response["callId"])
            if response["ok"]:
                return {}
        self._fail(task_id, response, stop=response["code"] in {"MODEL_RESULT_UNAVAILABLE", "PATCH_CONFLICT",
                                                              "PATCH_APPLY_FAILED", "PATCH_CALL_MISMATCH"})
        return {}

    def _fail(self, task_id, response, *, stop=False):
        if self.store.inspect(task_id)["status"] not in ACTIVE:
            return
        self.store.record_failure(task_id, "generating", response["code"], path=response.get("path"),
                                  check=response.get("check"), stop=stop)

    def _verify(self, state):
        task_id = state["task_id"]
        task = self.store.inspect(task_id)
        if task["status"] in ACTIVE and _round_event(task, "ROUND_FAILED") is None:
            self.coordinator.pipeline.run(task_id, model_context=self.coordinator.model_context, graph=True)
        return {}

    def _repair(self, state):
        task_id = state["task_id"]
        task = self.store.inspect(task_id)
        if task["status"] in ACTIVE and task["repairRounds"] == state["repair_round"]:
            self.store.begin_repair(task_id)
        return {}

    def _publish(self, state):
        if self.publish_delivery is not None:
            target = next(iter(self.store.pending_automatic_deliveries(
                self.fingerprint, task_id=state["task_id"])), None)
            if target is not None:
                try:
                    self.publish_delivery({"deliveryVersion": 1, "type": "delivery.publish", **target})
                except DeliveryError as error:
                    self.store.fail_automatic_delivery(target["requestId"], error.code)
        return {}

    def _result(self, task_id):
        task = self.store.inspect(task_id)
        if task["status"] == "built":
            report = task["builds"][-1]
            try:
                path = self.store.root / report["artifact"]["path"]
                no_links(path)
                if not path.is_file():
                    self.store.export_build(task_id)
            except (OSError, TaskError):
                report.update(exported=False, exportCode="EXPORT_FAILED")
            return report
        failure = _round_event(task, "ROUND_FAILED") or {}
        return {"ok": False, "taskId": task_id, "status": task["status"], "deliverable": False,
                "code": task["stopCode"] or failure.get("errorCode", "BUILD_FAILED")}
