"""Prepare a development request and invoke it after task budget reservation."""

import json

from workflows import invoke_reserved_model, langchain_step


DEFAULT_GENERATION_WORKFLOW = "legacy"
GENERATION_WORKFLOWS = (DEFAULT_GENERATION_WORKFLOW, "langchain")
PRODUCTION_WORKFLOWS = (*GENERATION_WORKFLOWS, "langgraph")


class PatchWorkflowError(RuntimeError):
    pass


def _prepare(inputs):
    spec, failure, allowed_paths, expected_checks, files = inputs
    payload = {
        "version": "plugin-development-request-v1",
        "spec": spec,
        "failure": {key: failure.get(key) for key in ("stage", "code", "path", "check")},
        "allowedPaths": allowed_paths,
        "expectedChecks": list(expected_checks),
        "files": files,
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class PatchWorkflow:
    def __init__(self, implementation=DEFAULT_GENERATION_WORKFLOW):
        if implementation not in GENERATION_WORKFLOWS:
            raise ValueError("GENERATION_WORKFLOW_INVALID")
        self.implementation = implementation
        self._prepare = _prepare
        self._invoke = invoke_reserved_model
        if implementation == "langchain":
            try:
                self._prepare = langchain_step(_prepare, "patch.prepare")
                self._invoke = langchain_step(invoke_reserved_model, "patch.invoke")
            except ImportError as error:
                raise PatchWorkflowError("GENERATION_WORKFLOW_DEPENDENCY_MISSING") from error

    def prepare(self, spec, failure, allowed_paths, expected_checks, files):
        return self._prepare((spec, failure, allowed_paths, expected_checks, files))

    def invoke(self, boundary, request, cancellation):
        return self._invoke((boundary, request, cancellation))
