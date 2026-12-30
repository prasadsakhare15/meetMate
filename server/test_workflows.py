import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

import workflow_routes
from meeting_registry import MeetingRegistry
from meeting_repository import MeetingRepository
from meeting_workflows import MeetingWorkflows, WorkflowInputError, WorkflowNotFound
from workflow_store import WorkflowStore


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = MeetingRepository(directory / "history.db")
        self.registry = MeetingRegistry(directory / "meetings", directory / "transcripts", repository=self.repo)
        self.llm = Mock()
        self.llm.generate_meeting_report.return_value = {
            "claims": [{"text": "SQLite was selected.", "source_ids": ["S1"], "category": "decision"}],
            "subject": "Meeting follow-up", "body": "We selected SQLite."}
        self.workflows = MeetingWorkflows(self.repo, lambda: self.llm)
        self.store = WorkflowStore(self.repo)

    def meeting(self, user="alice", count=1):
        meeting_id = str(uuid4())
        state, _ = self.registry.get_or_create(meeting_id, user)
        state.store.add_segments([{"speaker": "OTHERS", "start": i * 10, "end": i * 10 + 5,
            "text": f"Decision {i}: we selected SQLite. " + "Details " * 160} for i in range(count)])
        self.registry.end(meeting_id, user)
        return meeting_id

    def test_graph_persists_scoped_report_and_review(self):
        meeting_id = self.meeting()
        run = self.workflows.run("alice", "follow_up_email", [meeting_id])
        self.assertEqual(run["status"], "draft")
        self.assertEqual(run["result"]["sources"][0]["meeting_id"], meeting_id)
        self.assertIsNone(self.store.get("bob", run["id"]))
        self.assertIsNone(self.store.review("bob", run["id"], run["updated_at"], approve=True))
        approved = self.store.review("alice", run["id"], run["updated_at"],
            {"subject": "Reviewed", "body": "Reviewed text"}, approve=True)
        self.assertEqual(approved["status"], "approved")
        with self.assertRaises(ValueError):
            self.store.review("alice", run["id"], run["updated_at"], approve=True)
        edited = self.store.review("alice", run["id"], approved["updated_at"],
            {"subject": "Updated", "body": "Updated text"})
        self.assertEqual(edited["status"], "draft")
        self.assertEqual(self.store.dashboard("bob")["recent_runs"], [])
        self.assertEqual(self.store.dashboard("alice")["meeting_count"], 1)

    def test_unknown_sources_and_other_users_are_rejected(self):
        meeting_id = self.meeting()
        with self.assertRaises(WorkflowNotFound):
            self.workflows.run("bob", "summary", [meeting_id])
        self.llm.generate_meeting_report.return_value["claims"][0]["source_ids"] = ["S99"]
        with self.assertRaises(ValueError):
            self.workflows.run("alice", "summary", [meeting_id])
        self.assertEqual(self.store.list("alice"), [])

    def test_long_transcript_is_sampled_and_marked_partial(self):
        meeting_id = self.meeting(count=40)
        run = self.workflows.run("alice", "progress", [meeting_id])
        evidence = self.llm.generate_meeting_report.call_args.args[1]
        self.assertLessEqual(len(evidence), 20)
        self.assertTrue(run["result"]["partial"])
        self.assertGreater(evidence[-1]["start"], 300)

    def test_http_validation_and_review(self):
        meeting_id = self.meeting()
        app = FastAPI()
        app.include_router(workflow_routes.router)
        with patch.object(workflow_routes, "REGISTRY", self.registry), \
             patch.object(workflow_routes, "LLMClient", return_value=self.llm), \
             patch("meeting_routes.users.verify_token", side_effect=lambda token: {"sub": token}), \
             patch("meeting_routes.users.get_user", side_effect=lambda user: {"user_id": user}), \
             TestClient(app) as client:
            alice = {"Authorization": "Bearer alice"}
            bob = {"Authorization": "Bearer bob"}
            path = "/meeting-workflows"
            self.assertEqual(client.post(path + "/run", headers=alice,
                json={"kind": "summary", "meeting_ids": []}).status_code, 422)
            self.assertEqual(client.post(path + "/run", headers=bob,
                json={"kind": "summary", "meeting_ids": [meeting_id]}).status_code, 404)
            response = client.post(path + "/run", headers=alice,
                json={"kind": "follow_up_email", "meeting_ids": [meeting_id]})
            self.assertEqual(response.status_code, 200)
            run = response.json()
            draft = {"version": run["updated_at"], "subject": "Review", "body": "Hello", "approve": True}
            url = path + "/" + run["id"] + "/draft"
            self.assertEqual(client.patch(url, headers=bob, json=draft).status_code, 404)
            self.assertEqual(client.patch(url, headers=alice, json=draft).json()["status"], "approved")
            self.assertEqual(client.patch(url, headers=alice, json=draft).status_code, 409)

    def test_empty_transcript_is_rejected(self):
        meeting_id = str(uuid4())
        self.registry.get_or_create(meeting_id, "alice")
        self.registry.end(meeting_id, "alice")
        with self.assertRaises(WorkflowInputError):
            self.workflows.run("alice", "summary", [meeting_id])
