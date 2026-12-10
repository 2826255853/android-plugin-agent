"""Desktop model workflows."""


def langchain_step(step, name):
    from langchain_core.runnables import RunnableLambda
    from langsmith import tracing_context

    runnable = RunnableLambda(step, name=name)

    def invoke(value):
        with tracing_context(enabled=False, parent=False):
            return runnable.invoke(value)

    return invoke


def invoke_reserved_model(call):
    boundary, request, cancellation = call
    return boundary.call(request, cancellation, pre_reserved=True)
