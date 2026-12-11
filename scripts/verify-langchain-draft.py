"""Compare the desktop draft workflows with synthetic conversations and model faults."""

import http.client
import json
import os
import runpy
import sqlite3
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch
from uuid import UUID

from langchain_core.runnables import RunnableLambda
from langchain_core.tracers.langchain import LangChainTracer
from langsmith.utils import tracing_is_enabled

from dialogue_coordinator import DialogueCoordinator, encode, envelope, timestamp
from dialogue_protocol import parse
from message_protocol import ProtocolError
from model_boundary import MAX_OUTPUT_TOKENS, RATES, ProviderReply, Usage
from openai_model import system_prompt
from receiver_inbox import Inbox
from task_runtime import TaskStore


SCRIPTS = Path(__file__).resolve().parent
B5 = runpy.run_path(str(SCRIPTS / "verify-stage-b5.py"))
B3 = runpy.run_path(str(SCRIPTS / "verify-stage-b3.py"))
KEY = ("fixture-phone", "draft-pilot", str(UUID(int=1, version=4)))
BODY = "虚构需求：我想做一个便签插件。"
RESERVE = RATES["mock"].ceiling(MAX_OUTPUT_TOKENS)
USAGE = Usage(40, 30)
CHARGE = RATES["mock"].cost(USAGE)


class RecordingProvider:
    def __init__(self, respond):
        self.respond = respond
        self.requests = []

    def invoke(self, request, stop):
        self.requests.append(request)
        return self.respond(stop)


class DraftPilotTests(unittest.TestCase):
    @contextmanager
    def scenario(self, implementation, provider):
        with TemporaryDirectory(prefix="draft-pilot-") as directory, closing(
            sqlite3.connect(":memory:", check_same_thread=False)
        ) as database:
            root = Path(directory)
            tasks = TaskStore(root / "tasks")
            inbox = Inbox(database)
            baseline = (patch("workflows.draft.langchain_step", side_effect=lambda step, name: step)
                        if implementation == "baseline" else nullcontext())
            with baseline:
                coordinator = DialogueCoordinator(inbox, provider, spec_store=root / "specs", task_store=tasks)
            database.executescript("""
                CREATE TABLE test_settlements (request_id TEXT NOT NULL);
                CREATE TRIGGER count_settlement AFTER UPDATE OF status ON dialogue_model_calls
                WHEN NEW.status IN ('completed', 'failed', 'uncertain')
                BEGIN INSERT INTO test_settlements VALUES (NEW.request_id); END;
            """)
            ids = count(100)
            with patch("dialogue_coordinator.uuid4", side_effect=lambda: UUID(int=next(ids), version=4)):
                message = dict(deviceId=KEY[0], projectId=KEY[1], messageId=KEY[2], createdAt=timestamp(),
                               body=BODY, bodySha256=sha256(BODY.encode()).hexdigest(),
                               sequence=1, messageType="user.message")
                oldest = datetime.now(timezone.utc) - timedelta(days=1)
                row, _ = inbox.save(message, timestamp(), oldest)
                coordinator.ingest(row)
                duplicate, _ = inbox.save(message, timestamp(), oldest)
                coordinator.ingest(duplicate)
                try:
                    yield coordinator, tasks
                finally:
                    coordinator.stop()

    def events(self, coordinator):
        page = coordinator.pull(envelope(KEY, "dialogue.pull", after=0, limit=20))
        self.assertFalse(page["hasMore"])
        return parse(encode(page))["events"]

    def submit(self, coordinator, head, kind, sequence, *, text=None):
        event = envelope(KEY, kind, sequence=sequence, eventId=str(UUID(int=sequence + 1, version=4)),
                         messageId=KEY[2], inReplyTo=head["eventId"], createdAt=timestamp())
        if kind != "phone.cancel":
            event.update(specVersion=head["specVersion"], specSha256=head["specSha256"])
        if text is not None:
            event["text"] = text
        event = parse(encode(event))
        self.assertFalse(coordinator.submit(event)["duplicate"])
        self.assertTrue(coordinator.submit(event)["duplicate"])
        return event

    def dispatch(self, coordinator):
        job = coordinator._claim()
        self.assertIsNotNone(job)
        coordinator._call(*job)
        coordinator._call(*job)  # An old in-memory dispatch cannot invoke or settle again.
        return self.events(coordinator)[-1]

    def snapshot(self, coordinator, provider):
        self.assertIsNone(coordinator._claim())
        ledger = coordinator.model_ledger(KEY[1])
        self.assertEqual(ledger["reserved_nano_usd"], 0)
        ids = [str(request.request_id) for request in provider.requests]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual([call["request_id"] for call in ledger["calls"]], ids)
        settled = coordinator.database.execute("SELECT request_id FROM test_settlements").fetchall()
        self.assertEqual(Counter(row[0] for row in settled), Counter(ids))
        for call in ledger["calls"]:
            del call["elapsed_ms"]
        events = self.events(coordinator)
        for event in events:
            event.pop("createdAt")
            event.pop("expiresAt", None)
        self.assertEqual([event["sequence"] for event in events], list(range(1, len(events) + 1)))
        requests = [dict(asdict(request), messages=[{"role": "system", "content": system_prompt(request)},
                                                    {"role": "user", "content": request.input_text}])
                    for request in provider.requests]
        return {"requests": requests, "events": events, "ledger": ledger}

    def review(self, implementation):
        complete = B5["COMPLETE"]
        revised = dict(complete, title="按日期整理的便签", reply="已更新便签方案。")
        candidates = iter((B5["INCOMPLETE"], complete, revised))
        provider = RecordingProvider(lambda _: ProviderReply(encode(next(candidates)), USAGE))
        with self.scenario(implementation, provider) as (coordinator, tasks):
            question = self.dispatch(coordinator)
            self.assertEqual("desktop.question", question["type"])
            first, second = question["questions"]
            answers = encode({"answers": [
                {"question": first["prompt"], "selectedOption": 0, "customText": ""},
                {"question": second["prompt"], "selectedOption": None, "customText": "按日期筛选"},
            ]})
            self.submit(coordinator, question, "phone.answer", 1, text=answers)
            review = self.dispatch(coordinator)
            self.assertEqual("desktop.review", review["type"])
            self.submit(coordinator, review, "phone.revise", 2, text="请补充按日期筛选的方案。")
            updated = self.dispatch(coordinator)
            self.assertEqual("desktop.review", updated["type"])
            self.assertNotEqual(review["specSha256"], updated["specSha256"])
            self.assertEqual([], tasks.ready_tasks())
            stale = envelope(KEY, "phone.confirm", sequence=3, eventId=str(UUID(int=20, version=4)),
                             messageId=KEY[2], inReplyTo=review["eventId"], createdAt=timestamp(),
                             specVersion=review["specVersion"], specSha256=review["specSha256"])
            with self.assertRaises(ProtocolError) as rejected:
                coordinator.submit(stale)
            self.assertEqual("STALE_EVENT", rejected.exception.code)
            confirmed = self.submit(coordinator, updated, "phone.confirm", 3)
            saved, = (coordinator.spec_store / KEY[1]).glob("v*.json")
            spec = json.loads(saved.read_text(encoding="utf-8"))
            self.assertEqual(dict(json.loads(updated["specJson"]), status="confirmed"), spec)
            task, = tasks.ready_tasks()
            self.assertEqual(confirmed["eventId"], tasks.inspect(task)["confirmationEventId"])
            self.assertEqual("confirmed", self.events(coordinator)[-1]["state"])
            snapshot = self.snapshot(coordinator, provider)
            self.assertEqual(3 * CHARGE, snapshot["ledger"]["charged_nano_usd"])
            _, answer, revision = (json.loads(request.input_text) for request in provider.requests)
            self.assertEqual(answers, answer["userInput"]["text"])
            self.assertEqual(question["questions"], answer["userInput"]["questions"])
            self.assertEqual(json.loads(review["specJson"]), revision["previousDraft"])
            return snapshot

    def model_fault(self, implementation, fault):
        started, stopped, release, returned = Event(), Event(), Event(), Event()

        def respond(stop):
            if fault == "invalid":
                return ProviderReply("{}", USAGE)
            started.set()
            if stop.wait(3):
                stopped.set()
            release.wait(3)
            returned.set()
            return ProviderReply(encode(B5["COMPLETE"]), USAGE)

        provider = RecordingProvider(respond)
        with self.scenario(implementation, provider) as (coordinator, _):
            if fault == "invalid":
                self.assertEqual("MODEL_INVALID_OUTPUT", self.dispatch(coordinator)["code"])
                expected = "failed", CHARGE, 1, "MODEL_INVALID_OUTPUT"
            else:
                key, request = coordinator._claim()
                if fault == "timeout":
                    request = replace(request, timeout_seconds=0.25)
                with ThreadPoolExecutor(max_workers=1) as executor:
                    call = executor.submit(coordinator._call, key, request)
                    try:
                        self.assertTrue(started.wait(3))
                        if fault == "cancel":
                            self.submit(coordinator, self.events(coordinator)[-1], "phone.cancel", 1)
                        call.result(timeout=4)
                        self.assertTrue(stopped.wait(3))
                    finally:
                        release.set()
                self.assertTrue(returned.wait(3))
                code = "MODEL_TIMEOUT" if fault == "timeout" else "MODEL_CANCELLED"
                expected = "uncertain", RESERVE, 0, code
                head = self.events(coordinator)[-1]
                self.assertEqual(head.get("code") if fault == "timeout" else head["state"],
                                 code if fault == "timeout" else "cancelled")
            snapshot = self.snapshot(coordinator, provider)
            call, = snapshot["ledger"]["calls"]
            self.assertEqual(expected, tuple(call[field] for field in
                                            ("status", "charged_nano_usd", "exact_charge", "error_code")))
            return snapshot

    def test_dialogue_parity_with_tracing_enabled_in_environment(self):
        with (
            patch.dict(os.environ, LANGSMITH_TRACING="true", LANGCHAIN_TRACING_V2="true"),
            patch.object(LangChainTracer, "__init__") as trace,
            patch.object(RunnableLambda, "invoke", autospec=True, side_effect=RunnableLambda.invoke) as invoke,
        ):
            self.assertTrue(tracing_is_enabled())
            baseline = self.review("baseline")
            invoke.assert_not_called()
            self.assertEqual(baseline, self.review("langchain"))
            self.assertEqual(["draft.prepare", "draft.invoke"] * 3, [call.args[0].name for call in invoke.call_args_list])
            trace.assert_not_called()

    def test_fault_parity(self):
        for fault in ("invalid", "timeout", "cancel"):
            with self.subTest(fault=fault):
                self.assertEqual(self.model_fault("baseline", fault), self.model_fault("langchain", fault))

    def test_receiver_restart_after_process_exits_during_dispatch(self):
        console = B3["Console"]
        with TemporaryDirectory(prefix="draft-pilot-restart-") as directory:
            home = Path(directory)
            args = {"task_store": home / "tasks"}
            with console(home, "127.0.0.1", interrupt="model", **args) as receiver:
                status = receiver.command("status")
                self.assertEqual(("langchain", "langgraph", "langgraph"),
                                 (status["draftWorkflow"], status["dialogueWorkflow"], status["generationWorkflow"]))
                paired = B3["pair"](receiver, KEY[0])
                message = B3["send"](paired, KEY[1])
                try:
                    receiver.post("/v1/messages", message, paired["credential"])
                except (OSError, http.client.HTTPException):
                    pass
                self.assertEqual(73, receiver.process.wait(timeout=10))
            with console(home, "127.0.0.1", **args) as receiver:
                self.assertEqual("langchain", receiver.command("status")["draftWorkflow"])
                receipt = receiver.post("/v1/messages", message, paired["credential"])
                self.assertEqual(200, receipt[0])
                self.assertEqual(receipt, receiver.post("/v1/messages", message, paired["credential"]))
                events = B3["pull"](receiver, B3["scope_of"](message), paired)["events"]
                self.assertEqual(["queued", "running", "MODEL_USAGE_UNCERTAIN"],
                                 [event.get("state", event.get("code")) for event in events])
                ledger = receiver.command(f"model ledger {KEY[1]}")
                row, = ledger["calls"]
                self.assertEqual(("uncertain", RESERVE, 0, "MODEL_USAGE_UNCERTAIN"),
                                 (row["status"], row["charged_nano_usd"], row["exact_charge"], row["error_code"]))
                self.assertEqual((RESERVE, 0), (ledger["charged_nano_usd"], ledger["reserved_nano_usd"]))
                receiver.stop(paired["credential"], B3["BODY"])


if __name__ == "__main__":
    unittest.main()
