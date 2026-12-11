"""Durable graph routing for dialogue sessions assigned to LangGraph."""

import hashlib
import sqlite3
from typing import TypedDict


class DialogueGraphError(RuntimeError):
    pass


class DialogueState(TypedDict, total=False):
    key: tuple[str, str, str]
    state: str
    active: bool
    desktop_sequence: int
    phone_sequence: int


class DialogueGraph:
    VERSION = "dialogue-v1"

    def __init__(self, coordinator, checkpoint_path):
        from langgraph.checkpoint.sqlite import SqliteSaver
        from langgraph.graph import END, START, StateGraph

        self.coordinator = coordinator
        self.connection = sqlite3.connect(checkpoint_path, check_same_thread=False)
        self.checkpointer = SqliteSaver(self.connection)
        self.checkpointer.setup()

        graph = StateGraph(DialogueState)
        graph.add_node("advance", self._advance)
        graph.add_node("wait_for_event", self._wait_for_event)
        graph.add_edge(START, "advance")
        graph.add_conditional_edges("advance", self._next_step, {
            "advance": "advance", "wait": "wait_for_event", "end": END,
        })
        graph.add_edge("wait_for_event", "advance")
        self.app = graph.compile(checkpointer=self.checkpointer)

    def close(self):
        self.connection.close()

    @staticmethod
    def thread_id(key):
        stable_scope = "\0".join(key).encode("utf-8")
        return "dialogue-" + hashlib.sha256(stable_scope).hexdigest()

    def config(self, key):
        return {"configurable": {"thread_id": self.thread_id(key)}}

    def _advance(self, state):
        key = tuple(state["key"])
        with self.coordinator.lock:
            session = self.coordinator._session(key)
        if session["state"] == "queued":
            job = self.coordinator._claim(key=key)
            if job is not None and job[1] is not None:
                self.coordinator._call(*job)
        with self.coordinator.lock:
            session = self.coordinator._session(key)
        return {
            "key": key,
            "state": session["state"],
            "active": bool(session["active"]),
            "desktop_sequence": session["desktop_sequence"],
            "phone_sequence": session["phone_sequence"],
        }

    @staticmethod
    def _next_step(state):
        if state["state"] == "queued" and state["active"]:
            return "advance"
        if state["state"] in {"waiting_for_user", "result_ready"}:
            return "wait"
        return "end"

    @staticmethod
    def _wait_for_event(state):
        from langgraph.types import interrupt

        event = interrupt({
            "deviceId": state["key"][0],
            "projectId": state["key"][1],
            "sessionId": state["key"][2],
            "desktopSequence": state["desktop_sequence"],
            "phoneSequence": state["phone_sequence"],
        })
        return {"resumed_phone_sequence": event["phoneSequence"]}

    def needs_advance(self, key, phone_sequence, state):
        snapshot = self.app.get_state(self.config(key))
        interrupted = any(task.interrupts for task in snapshot.tasks)
        if interrupted:
            return (state not in {"waiting_for_user", "result_ready"}
                    or phone_sequence > snapshot.values.get("phone_sequence", 0))
        return bool(snapshot.next) or state in {"waiting_for_user", "result_ready"}

    def advance(self, key):
        from langgraph.types import Command
        from langsmith import tracing_context

        config = self.config(key)
        snapshot = self.app.get_state(config)
        interrupted = any(task.interrupts for task in snapshot.tasks)
        with tracing_context(enabled=False, parent=False):
            if interrupted:
                with self.coordinator.lock:
                    session = self.coordinator._session(key)
                self.app.invoke(Command(resume={"phoneSequence": session["phone_sequence"]}), config,
                                durability="sync")
            else:
                self.app.invoke(None if snapshot.next else {"key": key}, config, durability="sync")

