"""Budgeted, resumable-by-query repair orchestration for Stage C.6."""

from __future__ import annotations

import json
import threading
from math import ceil
from uuid import UUID

from generation_response import GenerationPatchCoordinator, PatchError, validate_response
from model_boundary import (
    DEVELOPMENT_PROMPT_VERSION, MAX_INPUT_BYTES, MAX_OUTPUT_TOKENS, RATES, Config,
    ModelBoundary, ModelError, Request,
)
from plugin_generation import GenerationPipeline, STATIC_CHECKS, _profile, _template_id, generate_files
from task_runtime import TaskError, TaskStore, digest, encoded
from workflows.patch import PatchWorkflow


class RepairCoordinator:
    def __init__(self, store: TaskStore, provider_config: Config, provider,
                 pipeline: GenerationPipeline, *, output_tokens: int = MAX_OUTPUT_TOKENS,
                 timeout_seconds: int = 30, patch_workflow: PatchWorkflow | None = None) -> None:
        self.store = store
        self.config = provider_config
        self.pipeline = pipeline
        self.output_tokens = output_tokens
        self.timeout_seconds = timeout_seconds
        self.boundary = ModelBoundary(provider_config, provider)
        self.patch_coordinator = GenerationPatchCoordinator(store)
        self.patch_workflow = patch_workflow if patch_workflow is not None else PatchWorkflow()

    @property
    def model_context(self):
        return {"provider": self.config.provider, "modelVersion": self.config.model,
                "promptVersion": DEVELOPMENT_PROMPT_VERSION}

    def run(self, task_id: str, *, orchestration="legacy", fingerprint=None, publish_delivery=None) -> dict:
        owner = self.store.bind_orchestration(task_id, orchestration)
        if owner == "langgraph":
            from workflows.production_graph import ProductionGraph

            if self.patch_workflow.implementation != "langchain":
                self.patch_workflow = PatchWorkflow("langchain")
            return ProductionGraph(self.store, self, fingerprint=fingerprint,
                                   publish_delivery=publish_delivery).run(task_id)
        while True:
            def generate_initial(spec):
                if _template_id(spec) != "generic":
                    return {"ok": True}
                response = self._request_patch(task_id, {
                    "stage": "generating", "code": "INITIAL_GENERATION", "path": None, "check": None,
                })
                if not response["ok"]:
                    return response
                return self.patch_coordinator.apply(task_id, response["content"])

            report = self.pipeline.run(task_id, model_context=self.model_context, generate_initial=generate_initial)
            if report.get("ok"):
                return report
            task = self.store.inspect(task_id)
            if task["status"] != "validating" and task["status"] != "generating":
                return report
            if not self._has_recorded_build_failure(task, report):
                return report
            if report.get("code") in {"WORKSPACE_ESCAPE", "WORKSPACE_UNSAFE", "TASK_ID_MISMATCH",
                                       "TOOL_NOT_ALLOWED", "PERMISSION_DENIED", "RESOURCE_HASH_MISMATCH",
                                       "PACKAGE_CORRUPT"}:
                return report
            fixed = self._repair_until_patch(task_id, report)
            if not fixed["ok"]:
                report.update(status=fixed["status"], repairStopCode=fixed["code"])
                if fixed.get("callId"):
                    report["modelCallId"] = fixed["callId"]
                return report

    @staticmethod
    def _has_recorded_build_failure(task: dict, report: dict) -> bool:
        if report.get("code") in {"BUILD_IN_PROGRESS", "REPAIR_REQUIRED", "TASK_TERMINAL", "TASK_NOT_RUNNING"}:
            return False
        return any(event["code"] == "BUILD_FAILED"
                   and event["details"].get("repairRound") == task["repairRounds"]
                   for event in reversed(task["events"]))

    def _repair_until_patch(self, task_id: str, failure: dict) -> dict:
        while True:
            started = self.store.begin_repair(task_id)
            if not started["ok"]:
                return {"ok": False, "status": started["status"], "code": started.get("code")}
            call_result = self._request_patch(task_id, failure)
            if call_result.get("uncertain"):
                return {"ok": False, "status": self.store.inspect(task_id)["status"],
                        "code": call_result["code"], "callId": call_result["callId"]}
            if not call_result["ok"]:
                recorded = self.store.record_failure(
                    task_id, "generating", call_result["code"], path=call_result.get("path"),
                    check=call_result.get("check"))
                if recorded["status"] not in {"generating", "validating"}:
                    return {"ok": False, "status": recorded["status"], "code": recorded.get("stopCode", call_result["code"])}
                failure = {"stage": "generating", "code": call_result["code"],
                           "path": call_result.get("path"), "check": call_result.get("check")}
                continue
            applied = self.patch_coordinator.apply(task_id, call_result["content"])
            if applied["ok"]:
                return {"ok": True, "status": self.store.inspect(task_id)["status"]}
            recorded = self.store.record_failure(
                task_id, "generating", applied["code"], path=applied.get("path"), check=applied.get("check"))
            if recorded["status"] not in {"generating", "validating"}:
                return {"ok": False, "status": recorded["status"], "code": recorded.get("stopCode", applied["code"])}
            failure = {"stage": "generating", "code": applied["code"],
                       "path": applied.get("path"), "check": applied.get("check")}

    def _request_patch(self, task_id: str, failure: dict, *, graph_round: int | None = None) -> dict:
        read_spec = self.store.tool(task_id, "read_spec", {})
        if not read_spec["ok"]:
            return {"ok": False, "callId": None, "code": read_spec["code"]}
        spec = read_spec["result"]["spec"]
        _profile(spec)
        names = sorted(set(generate_files(spec)) - {"manifest.json"})
        files = {}
        for name in names:
            read = self.store.tool(task_id, "read_file", {"path": name})
            if read["ok"]:
                files[name] = {"sha256": read["result"]["sha256"], "content": read["result"]["content"]}
        input_text = self.patch_workflow.prepare(spec, failure, names, STATIC_CHECKS, files)
        try:
            if len(input_text.encode("utf-8")) > MAX_INPUT_BYTES:
                return {"ok": False, "callId": None, "code": "MODEL_INPUT_TOO_LARGE"}
        except UnicodeError:
            return {"ok": False, "callId": None, "code": "MODEL_CONFIG_INVALID"}

        reserve = ceil(RATES[self.config.provider].ceiling(self.output_tokens) / 1000)
        request_sha256 = None
        if graph_round is not None:
            request_sha256 = digest(encoded([self.config.provider, self.config.model, DEVELOPMENT_PROMPT_VERSION,
                                              self.output_tokens, input_text]))
        reservation = self.store.reserve_model_call(task_id, reserve, graph_round=graph_round,
                                                    request_sha256=request_sha256)
        if not reservation["ok"]:
            return {"ok": False, "callId": None, "code": reservation["code"]}
        call_id = reservation["callId"]
        request_id = UUID(hex=call_id.removeprefix("call-"))
        request = Request(
            request_id=request_id, project_id=spec["projectId"], session_id=request_id,
            input_text=input_text, timeout_seconds=self.timeout_seconds,
            output_tokens=self.output_tokens, prompt_version=DEVELOPMENT_PROMPT_VERSION,
        )
        cancelled = threading.Event()
        watcher_done = threading.Event()

        def watch_task():
            while not watcher_done.wait(0.1):
                try:
                    current = self.store.inspect(task_id)
                    if current["status"] in {"cancelled", "stopped", "failed", "built"}:
                        cancelled.set()
                        return
                except (TaskError, OSError):
                    cancelled.set()
                    return

        if graph_round is not None:
            dispatched = self.store.dispatch_graph_call(task_id, call_id, request_sha256=request_sha256)
            if not dispatched["ok"]:
                return dispatched
        watcher = threading.Thread(target=watch_task, daemon=True)
        watcher.start()
        try:
            result = self.patch_workflow.invoke(self.boundary, request, cancelled)
        except ModelError as error:
            self.store.mark_model_call_uncertain(task_id, call_id, error.code)
            return {"ok": False, "uncertain": True, "callId": call_id, "code": error.code}
        finally:
            watcher_done.set()
            watcher.join(timeout=1)

        receipt = result.receipt
        if receipt.usage_uncertain:
            self.store.mark_model_call_uncertain(task_id, call_id, receipt.error or "MODEL_USAGE_UNCERTAIN")
            return {"ok": False, "uncertain": True, "callId": call_id,
                    "code": receipt.error or "MODEL_USAGE_UNCERTAIN"}
        actual = ceil(receipt.charged_nano_usd / 1000)
        error = receipt.error or ("MODEL_INVALID_OUTPUT" if result.candidate is None else None)
        if graph_round is not None and error is None:
            try:
                validate_response(result.candidate, spec, set(names))
            except PatchError as invalid:
                error = invalid.code
        content = json.dumps(result.candidate, ensure_ascii=False) if error is None else None
        settled = self.store.settle_model_call(task_id, call_id, actual, candidate_json=content, error_code=error)
        if not settled["ok"]:
            return {"ok": False, "callId": call_id, "code": settled.get("code", "MODEL_SETTLEMENT_FAILED")}
        if error:
            return {"ok": False, "callId": call_id, "code": error}
        return {"ok": True, "callId": call_id, "content": content}
