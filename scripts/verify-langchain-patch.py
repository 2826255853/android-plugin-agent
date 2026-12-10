"""Compare generation and repair through the legacy and LangChain patch workflows."""

import json
import os
import runpy
import sys
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from langchain_core.runnables import RunnableLambda
from langchain_core.tracers.langchain import LangChainTracer
from langsmith.utils import tracing_is_enabled

import plugin_generation
from model_boundary import (
    DEVELOPMENT_PROMPT_VERSION, MAX_OUTPUT_TOKENS, MAX_PROJECT_BUDGET, MOCK_MODEL, RATES, Config, MockProvider,
)
from plugin_generation import GenerationPipeline, generate_files
from plugin_repair import RepairCoordinator
from task_runtime import TaskStore, digest
from workflows.patch import GENERATION_WORKFLOWS, PatchWorkflow


C6 = runpy.run_path(str(Path(__file__).with_name("verify-stage-c6.py")))
SANDBOX = C6["SandboxConfig"](Path("qemu.exe"), Path("image"), "0" * 64, "0" * 64)
PASSED = C6["StageC6Tests"].pass_isolation


class RecordingProvider(MockProvider):
    def __init__(self, store, task_id, changes=None):
        self.store, self.task_id = store, task_id
        self.changes = changes or {}
        self.requests = []

    def invoke(self, request, stop):
        task = self.store.inspect(self.task_id)
        call = next(call for call in task["modelCalls"] if call["request_id"] == request.request_id.hex)
        assert call["status"] == "reserved"
        self.requests.append(request)
        reply = super().invoke(request, stop)
        if not self.changes:
            return reply
        candidate = json.loads(reply.content)
        candidate["patches"][0].update(self.changes)
        return replace(reply, content=json.dumps(candidate, ensure_ascii=False))


class PatchWorkflowTests(unittest.TestCase):
    def create_task(self, **limits):
        directory = TemporaryDirectory(prefix="langchain-patch-")
        self.addCleanup(directory.cleanup)
        store = TaskStore(Path(directory.name) / "tasks")
        spec = dict(C6["QUICK"], status="confirmed", goal="在本机记录虚构的标题和正文。")
        task_id = store.create(spec, **{"max_cost_micros": 100_000, **limits})["taskId"]
        return store, task_id, spec

    def run_task(self, store, task_id, workflow, provider, *, fail_build_once=False):
        results = [C6["BUILD_FAILURE"]] if fail_build_once else []

        def isolate(config, profile, files, **kwargs):
            return results.pop() if results else PASSED(config, profile, files, **kwargs)

        with patch("plugin_generation.run_isolated", side_effect=isolate):
            return RepairCoordinator(
                store, Config("mock", MOCK_MODEL, MAX_PROJECT_BUDGET), provider,
                GenerationPipeline(store, SANDBOX), patch_workflow=PatchWorkflow(workflow),
            ).run(task_id)

    def successful_repair(self, workflow):
        store, task_id, spec = self.create_task()
        provider = RecordingProvider(store, task_id)
        report = self.run_task(store, task_id, workflow, provider, fail_build_once=True)
        self.assertTrue(report["ok"], report)
        state = store.inspect(task_id)
        self.assertEqual(1, state["repairRounds"])
        self.assertEqual(0, state["reservedMicros"])
        self.assertEqual(2, len(state["modelCalls"]))
        requests = []
        for request, call in zip(provider.requests, state["modelCalls"], strict=True):
            self.assertEqual("settled", call["status"])
            self.assertEqual(request.request_id.hex, call["request_id"])
            self.assertEqual(DEVELOPMENT_PROMPT_VERSION, request.prompt_version)
            self.assertEqual(spec, json.loads(request.input_text)["spec"])
            requests.append(request.input_text)
        self.assertEqual(
            ["INITIAL_GENERATION", "ISOLATION_WORKLOAD_FAILED"],
            [json.loads(request)["failure"]["code"] for request in requests],
        )
        self.assertEqual(2, sum(event["code"] == "MODEL_COST_SETTLED" for event in state["events"]))
        return requests, state["spentMicros"], report["artifact"]["sha256"]

    def test_generation_and_repair_match_and_suppress_langsmith(self):
        original_invoke = RunnableLambda.invoke
        ran = []

        def observe(runnable, *args, **kwargs):
            self.assertFalse(tracing_is_enabled())
            ran.append(runnable.name)
            return original_invoke(runnable, *args, **kwargs)

        legacy = self.successful_repair("legacy")
        with (
            patch.dict(os.environ, LANGCHAIN_TRACING_V2="true", LANGSMITH_TRACING="true"),
            patch.object(RunnableLambda, "invoke", observe),
            patch.object(LangChainTracer, "__init__") as trace,
        ):
            self.assertEqual(legacy, self.successful_repair("langchain"))
            trace.assert_not_called()
        self.assertEqual(["patch.prepare", "patch.invoke"] * 2, ran)

    def test_invalid_paths_and_stale_hash_leave_workspace_at_baseline(self):
        for workflow in GENERATION_WORKFLOWS:
            cases = [
                ({"path": "../escape.js"}, "PATCH_PATH_NOT_ALLOWED"),
                ({"expectedSha256": "0" * 64}, "PATCH_CONFLICT"),
            ]
            for changes, code in cases:
                with self.subTest(workflow=workflow, code=code):
                    store, task_id, spec = self.create_task(max_repair_rounds=0)
                    provider = RecordingProvider(store, task_id, changes)
                    report = self.run_task(store, task_id, workflow, provider)
                    state = store.inspect(task_id)
                    self.assertFalse(report["ok"])
                    self.assertEqual(code, report["code"])
                    self.assertEqual("settled", state["modelCalls"][0]["status"])
                    self.assertEqual(1, len(provider.requests))
                    self.assertFalse(any(event["code"] == "PATCH_REVISION_COMMITTED" for event in state["events"]))
                    root = store.workspaces / task_id
                    self.assertFalse((root.parent / "escape.js").exists())
                    self.assertEqual(generate_files(spec), {file.name: file.read_bytes() for file in root.iterdir()})

    def test_budget_refusal_precedes_dispatch(self):
        one_reservation = ceil(RATES["mock"].ceiling(MAX_OUTPUT_TOKENS) / 1000)
        for workflow in GENERATION_WORKFLOWS:
            for budget, fail_build, expected_calls, result_key in (
                (1, False, 0, "code"),
                (one_reservation, True, 1, "repairStopCode"),
            ):
                with self.subTest(workflow=workflow, expected_calls=expected_calls):
                    store, task_id, _ = self.create_task(max_cost_micros=budget)
                    provider = RecordingProvider(store, task_id)
                    report = self.run_task(store, task_id, workflow, provider, fail_build_once=fail_build)
                    state = store.inspect(task_id)
                    self.assertFalse(report["ok"])
                    self.assertEqual("COST_LIMIT", report[result_key])
                    self.assertEqual("COST_LIMIT", state["stopCode"])
                    self.assertEqual(expected_calls, len(provider.requests))
                    self.assertEqual(["settled"] * expected_calls, [call["status"] for call in state["modelCalls"]])
                    self.assertEqual(0, state["reservedMicros"])

    def test_manual_cli_uses_workflow_with_an_existing_task(self):
        store, task_id, _ = self.create_task()
        args = ["plugin_generation.py", "--store", str(store.root), "run", task_id, "--qemu", "qemu.exe",
                "--image", "image", "--generation-workflow", "langchain"]
        output = StringIO()
        with (
            patch.object(sys, "argv", args),
            patch.object(plugin_generation.SandboxConfig, "load", return_value=SANDBOX),
            patch.object(plugin_generation, "run_isolated", side_effect=PASSED),
            patch.object(plugin_generation, "PatchWorkflow", side_effect=PatchWorkflow) as workflow,
            redirect_stdout(output),
        ):
            self.assertEqual(0, plugin_generation.main())
        workflow.assert_called_once_with("langchain")
        report = json.loads(output.getvalue())
        self.assertEqual(1, report["modelCalls"])
        self.assertEqual(digest(store.export_build(task_id).read_bytes()), report["artifact"]["sha256"])


if __name__ == "__main__":
    unittest.main()
