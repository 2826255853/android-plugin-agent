"""Run confirmed ready tasks while the desktop receiver is active."""

from __future__ import annotations

import threading
from pathlib import Path

from execution_isolation import SandboxConfig
from model_boundary import Config, MockProvider
from openai_model import OpenAIProvider
from plugin_generation import GenerationPipeline
from plugin_repair import RepairCoordinator
from relay_model import RelayProvider


DEFAULT_RUNTIME = Path.home() / "AppData" / "Local" / "AndroidPluginAgent-C4"


class AutomaticGeneration:
    def __init__(self, store, model_config: Config, *, runtime: Path = DEFAULT_RUNTIME,
                 poll_seconds: float = 1.0):
        self.store = store
        self.model_config = model_config
        self.runtime = Path(runtime)
        self.poll_seconds = poll_seconds
        self.stopped = threading.Event()
        self.wake = threading.Event()
        self.worker = threading.Thread(target=self._work, name="automatic-generation", daemon=True)

    def start(self):
        self.worker.start()

    def stop(self):
        self.stopped.set()
        self.wake.set()
        self.worker.join()

    def _run(self, task_id: str):
        qemu = self.runtime / "qemu-runtime" / "qemu-system-x86_64.exe"
        image = self.runtime / "image"
        if not qemu.is_file() or not image.is_dir():
            return False
        isolation = SandboxConfig.load(qemu.resolve(), image.resolve())
        pipeline = GenerationPipeline(self.store, isolation, scratch=self.store.root / "isolation-runs")
        providers = {"mock": MockProvider, "openai": OpenAIProvider, "kakou": RelayProvider}
        coordinator = RepairCoordinator(self.store, self.model_config,
                                        providers[self.model_config.provider](), pipeline)
        result = coordinator.run(task_id)
        if not result.get("ok"):
            print(f"automatic generation {task_id}: {result.get('code', 'BUILD_FAILED')}", flush=True)
        return True

    def _work(self):
        while not self.stopped.is_set():
            try:
                tasks = self.store.ready_tasks()
                if tasks and self._run(tasks[0]):
                    continue
            except Exception as error:
                print(f"automatic generation unavailable: {type(error).__name__}", flush=True)
            self.wake.wait(self.poll_seconds)
            self.wake.clear()
