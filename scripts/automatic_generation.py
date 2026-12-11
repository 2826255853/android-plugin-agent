"""Build confirmed tasks and publish their successful snapshots while the receiver is active."""

from __future__ import annotations

import sys
import threading
from pathlib import Path

from execution_isolation import SandboxConfig
from model_boundary import Config, MockProvider
from openai_model import OpenAIProvider
from plugin_delivery import DeliveryError
from plugin_generation import GenerationPipeline
from plugin_repair import RepairCoordinator
from relay_model import RelayProvider
from workflows.patch import PatchWorkflow
from workflows.production_graph import ProductionGraph


DEFAULT_RUNTIME = Path.home() / "AppData" / "Local" / "AndroidPluginAgent-C4"


class AutomaticGeneration:
    def __init__(self, store, model_config: Config, *, fingerprint: str, publish_delivery,
                 runtime: Path = DEFAULT_RUNTIME,
                 poll_seconds: float = 1.0, patch_workflow: PatchWorkflow | None = None, workflow=None):
        self.store = store
        self.model_config = model_config
        self.fingerprint = fingerprint
        self.publish_delivery = publish_delivery
        self.runtime = Path(runtime)
        self.poll_seconds = poll_seconds
        self.patch_workflow = patch_workflow if patch_workflow is not None else PatchWorkflow()
        self.workflow = workflow or self.patch_workflow.implementation
        self.orchestration = "langgraph" if self.workflow == "langgraph" else "legacy"
        self.stopped = threading.Event()
        self.wake = threading.Event()
        self.environment_unavailable = False
        self.worker = threading.Thread(target=self._work, name="automatic-generation", daemon=True)

    def start(self):
        self.worker.start()

    def stop(self):
        self.stopped.set()
        self.wake.set()
        self.worker.join()

    def _run(self, task_id: str):
        task = self.store.inspect(task_id)
        if task["orchestration"] == "langgraph" and task["status"] in {"built", "cancelled", "failed", "stopped"}:
            result = ProductionGraph(self.store, fingerprint=self.fingerprint,
                                     publish_delivery=self.publish_delivery).run(task_id)
            return result.get("code") != "BUILD_IN_PROGRESS"
        qemu = self.runtime / "qemu-runtime" / "qemu-system-x86_64.exe"
        image = self.runtime / "image"
        try:
            if not all(path.is_file() for path in (qemu, image / "vmlinuz", image / "rootfs.cpio.gz")):
                self.environment_unavailable = True
                return False
            isolation = SandboxConfig.load(qemu.resolve(), image.resolve())
        except (OSError, ValueError, KeyError, TypeError):
            self.environment_unavailable = True
            return False
        self.environment_unavailable = False
        pipeline = GenerationPipeline(self.store, isolation, scratch=self.store.root / "isolation-runs")
        providers = {"mock": MockProvider, "openai": OpenAIProvider, "kakou": RelayProvider}
        coordinator = RepairCoordinator(self.store, self.model_config,
                                        providers[self.model_config.provider](), pipeline,
                                        patch_workflow=self.patch_workflow)
        result = coordinator.run(task_id, orchestration=self.orchestration,
                                 fingerprint=self.fingerprint, publish_delivery=self.publish_delivery)
        if result.get("code") == "BUILD_IN_PROGRESS":
            return False
        if not result.get("ok"):
            print(f"automatic generation {task_id}: {result.get('code', 'BUILD_FAILED')}", file=sys.stderr, flush=True)
        return True

    def _publish_built(self):
        for target in self.store.pending_automatic_deliveries(self.fingerprint):
            if self.stopped.is_set():
                break
            if self.store.inspect(target["taskId"])["orchestration"] == "langgraph":
                ProductionGraph(self.store, fingerprint=self.fingerprint,
                                publish_delivery=self.publish_delivery).run(target["taskId"])
                continue
            try:
                self.publish_delivery({"deliveryVersion": 1, "type": "delivery.publish", **target})
            except DeliveryError as error:
                self.store.fail_automatic_delivery(target["requestId"], error.code)
                print(f"automatic delivery {target['taskId']}: {error.code}", file=sys.stderr, flush=True)

    def _work(self):
        while not self.stopped.is_set():
            try:
                self._publish_built()
                tasks = self.store.resumable_graph_tasks() + self.store.ready_tasks()
                if tasks and self._run(tasks[0]):
                    continue
            except Exception as error:
                print(f"automatic generation unavailable: {type(error).__name__}", file=sys.stderr, flush=True)
            self.wake.wait(self.poll_seconds)
            self.wake.clear()
