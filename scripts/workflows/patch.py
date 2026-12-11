"""Prepare a development request and invoke it after task budget reservation."""

import json

from workflows import invoke_reserved_model, langchain_step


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
    def __init__(self):
        try:
            self._prepare = langchain_step(_prepare, "patch.prepare")
            self._invoke = langchain_step(invoke_reserved_model, "patch.invoke")
        except ImportError as error:
            raise PatchWorkflowError("GENERATION_WORKFLOW_DEPENDENCY_MISSING") from error

    def prepare(self, spec, failure, allowed_paths, expected_checks, files):
        return self._prepare((spec, failure, allowed_paths, expected_checks, files))

    def invoke(self, boundary, request, cancellation):
        return self._invoke((boundary, request, cancellation))
