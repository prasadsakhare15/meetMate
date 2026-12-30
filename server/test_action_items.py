import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

import action_routes
from action_extraction import ActionWorker, explicit_date, transcript_batches, validate_items
from action_store import ActionStore
from meeting_registry import MeetingRegistry
from meeting_repository import MeetingRepository


class ActionTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = MeetingRepository(directory / "history.db")
        self.registry = MeetingRegistry(directory / "meetings", directory / "transcripts", repository=self.repo)
        self.store = ActionStore(self.repo)
        self.llm = Mock()
        self.worker = ActionWorker(self.repo, lambda: self.llm)

    def meeting(self, user="alice", segments=None):
        meeting_id = str(uuid4())
        state, _ = self.registry.get_or_create(meeting_id, user)
        state.store.add_segments(segments or [{"speaker": "OTHERS", "start": 10, "end": 15,
            "text": "Alex will send the report by 2026-10-12."}])
        self.registry.end(meeting_id, user)
        return meeting_id

    def response(self, batch):
        return {"items": [{"description": "Send the report", "assignee": "Alex",
                           "deadline_text": "2026-10-12", "source_indices": [batch[0]["index"]]}]}

    def test_extract_review_and_retention(self):
        meeting_id = self.meeting()
        self.llm.extract_action_items.side_effect = self.response
        self.assertEqual(self.store.job_status("alice", meeting_id)["status"], "pending")
        self.assertTrue(self.worker.process_one())
        self.assertFalse(self.worker.process_one())
        item = self.store.list_items("alice")[0]
        self.assertEqual((item["assignee"], item["due_date"], item["source_start"]), ("Alex", "2026-10-12", 10))
        self.assertEqual(self.store.list_items("bob"), [])
        self.store.update("alice", item["id"], {"status": "Completed", "description": "Send final report"})
        self.store.enqueue("alice", meeting_id)
        self.assertFalse(self.worker.process_one())
        self.assertEqual(self.store.list_items("alice", overdue=True), [])
        self.repo.expire_before(10**12)
        saved = self.store.list_items("alice")[0]
        self.assertEqual(saved["description"], "Send final report")
        self.assertIsNone(saved["source_text"])

    def test_validation_keeps_only_explicit_fields(self):
        batch = transcript_batches([{"speaker": "YOU", "start": 0, "end": 2, "text": "Send it by Friday."}])[0]
        items = validate_items({"items": [{"description": "Send it", "assignee": "Alex", "deadline_text": "Friday",
            "source_indices": [0]}, {"description": "Invented", "source_indices": [99]}]}, batch)
        self.assertEqual(len(items), 1)
        self.assertIsNone(items[0]["assignee"])
        self.assertEqual(items[0]["deadline_text"], "Friday")
        self.assertIsNone(items[0]["due_date"])
        self.assertEqual(explicit_date("by October 12, 2026"), "2026-10-12")

    def test_retry_resumes_from_checkpoint(self):
        segments = [{"speaker": "OTHERS", "start": i * 20, "end": i * 20 + 5,
                     "text": f"Alex will send report {i} by 2026-10-12. " + "x" * 2800} for i in range(8)]
        meeting_id = self.meeting(segments=segments)
        self.llm.extract_action_items.side_effect = [self.response(transcript_batches(segments)[0]), RuntimeError("offline")]
        self.worker.process_one()
        self.assertEqual(self.store.job_status("alice", meeting_id)["status"], "retry")
        connection = self.repo._connect()
        try:
            with connection:
                row = connection.execute("SELECT next_batch FROM action_jobs WHERE meeting_id = ?", (meeting_id,)).fetchone()
                self.assertEqual(row[0], 1)
                connection.execute("UPDATE action_jobs SET available_at = 0")
        finally:
            connection.close()
        self.llm.extract_action_items.side_effect = lambda batch: {"items": []}
        self.worker.process_one()
        self.assertEqual(self.store.job_status("alice", meeting_id)["status"], "done")
        self.assertEqual(len(self.store.list_items("alice")), 1)

    def test_http_edit_delete_and_manual_extract(self):
        meeting_id = self.meeting()
        self.llm.extract_action_items.side_effect = self.response
        self.worker.process_one()
        app = FastAPI()
        app.include_router(action_routes.router)
        app.state.action_worker = self.worker
        with patch.object(action_routes, "REGISTRY", self.registry), \
             patch("meeting_routes.users.verify_token", side_effect=lambda token: {"sub": token}), \
             patch("meeting_routes.users.get_user", side_effect=lambda user: {"user_id": user}), \
             TestClient(app) as client:
            alice = {"Authorization": "Bearer alice"}
            bob = {"Authorization": "Bearer bob"}
            item = client.get("/action-items", headers=alice).json()["items"][0]
            path = f"/action-items/{item['id']}"
            self.assertEqual(client.patch(path, headers=bob, json={"status": "Completed"}).status_code, 404)
            self.assertEqual(client.patch(path, headers=alice, json={"status": "In Progress", "due_date": "2020-01-01"}).status_code, 200)
            self.assertTrue(client.get("/action-items?overdue=true", headers=alice).json()["items"][0]["overdue"])
            self.assertEqual(client.patch(path, headers=alice, json={"status": None}).status_code, 422)
            self.assertEqual(client.post(f"/action-items/meetings/{meeting_id}/extract", headers=bob).status_code, 404)
            self.assertEqual(client.post(f"/action-items/meetings/{meeting_id}/extract", headers=alice).json()["status"], "done")
            self.assertEqual(client.delete(path, headers=alice).status_code, 200)
            self.assertEqual(client.get("/action-items", headers=alice).json()["items"], [])


if __name__ == "__main__":
    unittest.main()
