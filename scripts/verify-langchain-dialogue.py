"""Exercise graph routing, durable waits, duplicate events, and checkpoint contents."""

import json
import runpy
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import UUID

from dialogue_coordinator import DialogueCoordinator, encode, envelope, timestamp
from message_protocol import ProtocolError
from model_boundary import ProviderReply, RATES, Usage
from receiver_inbox import Inbox
from task_runtime import TaskStore
from workflows.dialogue_graph import DialogueGraph

SCRIPTS = Path(__file__).resolve().parent
B5 = runpy.run_path(str(SCRIPTS / "verify-stage-b5.py"))
KEY = ("fixture-phone", "graph-dialogue", str(UUID(int=1, version=4)))
BODY = "虚构需求：我想做一个便签插件。"


class FixedProvider:
    def __init__(self):
        self.requests = []

    def invoke(self, request, stop):
        self.requests.append(request)
        return ProviderReply(encode(B5["INCOMPLETE"]), Usage(40, 30))


class ReviewProvider(FixedProvider):
    def invoke(self, request, stop):
        self.requests.append(request)
        return ProviderReply(encode(B5["COMPLETE"]), Usage(40, 30))


class DialogueGraphTests(unittest.TestCase):
    def coordinator(self, root, inbox, provider, *, task_store=None):
        return DialogueCoordinator(
            inbox, provider, spec_store=root / "specs", task_store=task_store,
            checkpoint_path=root / "checkpoints.sqlite3",
        )

    def add_message(self, inbox, key=KEY, sequence=1):
        body_digest = sha256(BODY.encode("utf-8")).hexdigest()
        received = datetime.now(timezone.utc)
        message = {"deviceId": key[0], "projectId": key[1], "messageId": key[2],
                   "createdAt": timestamp(), "body": BODY, "bodySha256": body_digest,
                   "sequence": sequence, "messageType": "user.message"}
        stored, _ = inbox.save(message, timestamp(), received - timedelta(days=1))
        return stored

    @staticmethod
    def cancel_event(head):
        return envelope(KEY, "phone.cancel", sequence=1, eventId=str(UUID(int=2, version=4)),
                        messageId=KEY[2], inReplyTo=head["eventId"], createdAt=timestamp())

    def test_old_wait_and_inactive_queue_handoff_preserves_event_order(self):
        with TemporaryDirectory(prefix="dialogue-graph-upgrade-") as directory, closing(
            sqlite3.connect(":memory:", check_same_thread=False)
        ) as database:
            root, inbox, provider = Path(directory), Inbox(database), FixedProvider()
            subsequent = (*KEY[:2], str(UUID(int=20, version=4)))
            legacy = self.coordinator(root, inbox, provider)
            legacy.ingest(self.add_message(inbox))
            legacy._call(*legacy._claim(key=KEY))
            legacy.ingest(self.add_message(inbox, subsequent, sequence=2))
            pull = envelope(KEY, "dialogue.pull", after=0, limit=20)
            history = legacy.pull(pull)
            with legacy.transaction():
                database.execute("UPDATE dialogue_sessions SET orchestration = 'legacy', graph_version = NULL")
            legacy.stop()

            coordinator = self.coordinator(root, inbox, provider)
            try:
                self.assertEqual(KEY, coordinator._next_graph_session())
                coordinator.graph.advance(KEY)
                self.assertEqual(history, coordinator.pull(pull))
                self.assertIsNone(coordinator._next_graph_session())
                self.assertEqual(1, len(provider.requests))
                cancel = self.cancel_event(history["events"][-1])
                self.assertFalse(coordinator.submit(cancel)["duplicate"])
                self.assertTrue(coordinator.submit(cancel)["duplicate"])
                coordinator.graph.advance(KEY)
                self.assertEqual(subsequent, coordinator._next_graph_session())
                coordinator.graph.advance(subsequent)
                self.assertEqual(2, len(provider.requests))
                self.assertIsNone(coordinator._next_graph_session())
                self.assertEqual("cancelled", coordinator._session(KEY)["state"])
            finally:
                coordinator.stop()

    def test_old_pending_confirmation_reuses_task_and_delivery_request(self):
        with TemporaryDirectory(prefix="dialogue-graph-intent-") as directory, closing(
            sqlite3.connect(":memory:", check_same_thread=False)
        ) as database:
            root, inbox, provider = Path(directory), Inbox(database), ReviewProvider()
            tasks = TaskStore(root / "tasks")
            legacy = self.coordinator(root, inbox, provider, task_store=tasks)
            legacy.ingest(self.add_message(inbox))
            legacy._call(*legacy._claim(key=KEY))
            review = legacy.pull(envelope(KEY, "dialogue.pull", after=0, limit=20))["events"][-1]
            confirmation = envelope(KEY, "phone.confirm", sequence=1, eventId=str(UUID(int=3, version=4)),
                                    messageId=KEY[2], inReplyTo=review["eventId"], createdAt=timestamp(),
                                    specVersion=review["specVersion"], specSha256=review["specSha256"])
            with patch.object(legacy, "_record_submission", side_effect=OSError("after task binding")):
                with self.assertRaises(OSError):
                    legacy.submit(confirmation, source_fingerprint="a" * 64, credential_id="fixture-credential")
            task_id, = tasks.ready_tasks()
            with tasks._transaction() as db:
                request_id, = db.execute("SELECT request_id FROM automatic_delivery_targets").fetchone()
                db.execute("UPDATE tasks SET orchestration = 'legacy', graph_version = NULL")
            with legacy.transaction():
                database.execute("UPDATE dialogue_sessions SET orchestration = 'legacy', graph_version = NULL")
                database.execute("UPDATE dialogue_confirmations SET production_orchestration = 'legacy'")
            legacy.stop()

            for _ in range(2):
                coordinator = self.coordinator(root, inbox, provider, task_store=tasks)
                try:
                    tasks.handoff_production()
                    self.assertTrue(coordinator.submit(confirmation)["duplicate"])
                    self.assertEqual("confirmed", coordinator._session(KEY)["state"])
                    self.assertEqual([task_id], tasks.ready_tasks())
                    self.assertEqual("production-v1", tasks.inspect(task_id)["graphVersion"])
                    with tasks._transaction() as db:
                        self.assertEqual([request_id], [row[0] for row in db.execute(
                            "SELECT request_id FROM automatic_delivery_targets")])
                finally:
                    coordinator.stop()
            self.assertEqual(1, len(provider.requests))

    def test_wait_restart_cancel_and_duplicate_submission(self):
        with TemporaryDirectory(prefix="dialogue-graph-") as directory, closing(
            sqlite3.connect(":memory:", check_same_thread=False)
        ) as database:
            root = Path(directory)
            inbox = Inbox(database)
            provider = FixedProvider()
            coordinator = self.coordinator(root, inbox, provider)
            stored = self.add_message(inbox)
            coordinator.ingest(stored)
            coordinator.ingest(stored)
            self.assertEqual(1, coordinator.database.execute(
                "SELECT COUNT(*) FROM dialogue_sessions WHERE session_id = ?", (KEY[2],)).fetchone()[0])
            session = coordinator._session(KEY)
            self.assertEqual(("langgraph", DialogueGraph.VERSION),
                             (session["orchestration"], session["graph_version"]))

            coordinator.graph.advance(KEY)
            page = coordinator.pull(envelope(KEY, "dialogue.pull", after=0, limit=20))
            self.assertEqual(list(range(1, len(page["events"]) + 1)),
                             [event["sequence"] for event in page["events"]])
            question = page["events"][-1]
            self.assertEqual("desktop.question", question["type"])
            self.assertEqual(1, len(provider.requests))
            snapshot = coordinator.graph.app.get_state(coordinator.graph.config(KEY))
            self.assertTrue(any(task.interrupts for task in snapshot.tasks))
            self.assertTrue(set(snapshot.values).issubset({
                "key", "state", "active", "desktop_sequence", "phone_sequence", "resumed_phone_sequence",
            }))
            self.assertFalse(any("spec" in name.lower() or "body" in name.lower()
                                 for name in snapshot.values))
            interrupt_payloads = [interrupt.value for task in snapshot.tasks for interrupt in task.interrupts]
            self.assertEqual({"deviceId", "projectId", "sessionId", "desktopSequence", "phoneSequence"},
                             set(interrupt_payloads[0]))

            cancel = self.cancel_event(question)
            first = coordinator.submit(cancel)
            coordinator.stop()
            coordinator = self.coordinator(root, inbox, provider)
            duplicate = coordinator.submit(cancel)
            self.assertFalse(first["duplicate"])
            self.assertTrue(duplicate["duplicate"])
            self.assertEqual(KEY, coordinator._next_graph_session())
            coordinator.graph.advance(KEY)
            state = coordinator._session(KEY)
            self.assertEqual("cancelled", state["state"])
            self.assertEqual(1, len(provider.requests))
            final = coordinator.graph.app.get_state(coordinator.graph.config(KEY))
            self.assertFalse(any(task.interrupts for task in final.tasks))
            coordinator.graph.connection.close()

    def test_expired_confirmation_refreshes_and_binds_one_task(self):
        with TemporaryDirectory(prefix="dialogue-graph-confirm-") as directory, closing(
            sqlite3.connect(":memory:", check_same_thread=False)
        ) as database:
            root = Path(directory)
            inbox = Inbox(database)
            provider = ReviewProvider()
            tasks = TaskStore(root / "tasks")
            coordinator = self.coordinator(root, inbox, provider, task_store=tasks)
            coordinator.ingest(self.add_message(inbox))
            coordinator.graph.advance(KEY)
            review = coordinator.pull(envelope(KEY, "dialogue.pull", after=0, limit=20))["events"][-1]
            self.assertEqual("desktop.review", review["type"])
            expired = dict(review, expiresAt=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
                           .replace("+00:00", "Z"))
            with coordinator.transaction():
                coordinator.database.execute("""
                    UPDATE dialogue_events SET payload = ? WHERE device_id = ? AND project_id = ?
                        AND session_id = ? AND direction = 'desktop' AND sequence = ?
                """, (encode(expired), *KEY, review["sequence"]))
            invalid = envelope(KEY, "phone.confirm", sequence=1, eventId=str(UUID(int=3, version=4)),
                               messageId=KEY[2], inReplyTo=review["eventId"], createdAt=timestamp(),
                               specVersion=review["specVersion"], specSha256=review["specSha256"])
            try:
                with self.assertRaises(ProtocolError) as rejected:
                    coordinator.submit(invalid)
                self.assertEqual("EXPIRED_EVENT", rejected.exception.code)
                self.assertEqual([], tasks.ready_tasks())

                refreshed = coordinator.pull(envelope(KEY, "dialogue.pull", after=0, limit=20))["events"][-1]
                confirmation = envelope(KEY, "phone.confirm", sequence=1, eventId=str(UUID(int=4, version=4)),
                                        messageId=KEY[2], inReplyTo=refreshed["eventId"], createdAt=timestamp(),
                                        specVersion=refreshed["specVersion"], specSha256=refreshed["specSha256"])
                first = coordinator.submit(confirmation)
                second = coordinator.submit(confirmation)
                self.assertFalse(first["duplicate"])
                self.assertTrue(second["duplicate"])
                self.assertEqual(KEY, coordinator._next_graph_session())
                coordinator.graph.advance(KEY)
                self.assertEqual(1, len(tasks.ready_tasks()))
                self.assertEqual("confirmed", coordinator._session(KEY)["state"])
                self.assertEqual(1, len(provider.requests))
            finally:
                coordinator.graph.connection.close()

    def test_cancelled_graph_discards_late_model_result(self):
        class DelayedProvider:
            def __init__(self):
                self.started = Event()
                self.release = Event()
                self.returned = Event()

            def invoke(self, request, stop):
                self.started.set()
                self.release.wait(3)
                self.returned.set()
                return ProviderReply(encode(B5["COMPLETE"]), Usage(40, 30))

        with TemporaryDirectory(prefix="dialogue-graph-late-") as directory, closing(
            sqlite3.connect(":memory:", check_same_thread=False)
        ) as database:
            root = Path(directory)
            inbox = Inbox(database)
            provider = DelayedProvider()
            coordinator = self.coordinator(root, inbox, provider)
            coordinator.ingest(self.add_message(inbox))
            try:
                with ThreadPoolExecutor(max_workers=1) as executor:
                    pending = executor.submit(coordinator.graph.advance, KEY)
                    self.assertTrue(provider.started.wait(3))
                    running = coordinator.pull(envelope(KEY, "dialogue.pull", after=0, limit=20))["events"][-1]
                    accepted = coordinator.submit(self.cancel_event(running))
                    self.assertFalse(accepted["duplicate"])
                    provider.release.set()
                    pending.result(timeout=5)
                self.assertTrue(provider.returned.is_set())
                self.assertEqual("cancelled", coordinator._session(KEY)["state"])
                events = coordinator.pull(envelope(KEY, "dialogue.pull", after=0, limit=20))["events"]
                self.assertEqual(list(range(1, len(events) + 1)), [event["sequence"] for event in events])
                self.assertFalse(any(event["type"] in {"desktop.question", "desktop.review"} for event in events))
                status, charge = coordinator.database.execute(
                    "SELECT status, charged_nano_usd FROM dialogue_model_calls").fetchone()
                self.assertEqual("completed", status)
                self.assertEqual(RATES["mock"].cost(Usage(40, 30)), charge)
            finally:
                provider.release.set()
                coordinator.graph.connection.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
