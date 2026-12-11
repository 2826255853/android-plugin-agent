"""Prepare a draft request and invoke it after the caller reserves its budget."""

from dialogue_draft import draft_input
from workflows import invoke_reserved_model, langchain_step


class DraftWorkflowError(RuntimeError):
    pass


def _prepare(inputs):
    return draft_input(**inputs)


class DraftWorkflow:
    def __init__(self):
        try:
            self._prepare = langchain_step(_prepare, "draft.prepare")
            self._invoke = langchain_step(invoke_reserved_model, "draft.invoke")
        except ImportError as error:
            raise DraftWorkflowError("DRAFT_WORKFLOW_DEPENDENCY_MISSING") from error

    def prepare(self, message, project_id, version, *, previous_spec=None, user_input=None):
        return self._prepare(dict(message=message, project_id=project_id, version=version,
                                  previous_spec=previous_spec, user_input=user_input))

    def invoke(self, boundary, request, cancellation):
        return self._invoke((boundary, request, cancellation))
