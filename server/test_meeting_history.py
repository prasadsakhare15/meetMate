import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

import meeting_routes
from meeting_registry import MeetingRegistry
from meeting_repository import MeetingRepository


class MeetingHistoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repository = MeetingRepository(self.directory / "history.db")
        self.registry = self.make_registry()

    def make_registry(self, repository=None, **kwargs):
        return MeetingRegistry(
            self.directory / "meetings", self.directory / "transcripts",
            repository=repository or self.repository, **kwargs,
        )

    def complete(self, owner="alice", registry=None):
        registry = registry or self.registry
        meeting_id = str(uuid4())
        state, _ = registry.get_or_create(meeting_id, owner)
        state.store.add_segments([{"speaker": "OTHERS", "start": 2, "end": 4,
                                   "text": "Use the event queue."}])
        state.save()
        registry.end(meeting_id, owner)
        return meeting_id

    def test_completed_history_survives_state_expiry_and_restart(self):
        meeting_id = self.complete()
        snapshot = self.directory / "meetings" / f"{meeting_id}.json"
        data = json.loads(snapshot.read_text(encoding="utf-8"))
        data["last_seen"] = time.time() - 1000
        snapshot.write_text(json.dumps(data), encoding="utf-8")
        restarted = self.make_registry(ttl=10)
        self.assertIsNone(restarted.get(meeting_id))
        self.assertFalse(snapshot.exists())
        result = self.repository.get_for_user("alice", meeting_id)
        self.assertEqual(result["segments"][0]["text"], "Use the event queue.")
        self.assertEqual(result["segment_count"], 1)
        self.assertIsNone(self.repository.get_for_user("bob", meeting_id))
        self.assertEqual(len(self.repository.list_for_user("alice", query="event queue")), 1)
        with self.assertRaisesRegex(ValueError, "already ended"):
            restarted.get_or_create(meeting_id, "alice")

    def test_imports_owned_legacy_completed_snapshots(self):
        legacy = MeetingRegistry(self.directory / "meetings", self.directory / "transcripts")
        meeting_id = self.complete(registry=legacy)
        self.assertIsNone(self.repository.get_for_user("alice", meeting_id))
        self.make_registry()
        self.assertIsNotNone(self.repository.get_for_user("alice", meeting_id))
        self.make_registry()
        self.assertEqual(len(self.repository.list_for_user("alice")), 1)

    def test_failed_archive_retries_without_losing_snapshot(self):
        with patch.object(self.repository, "save_completed", side_effect=OSError("disk busy")):
            with self.assertLogs("meeting_registry", level="ERROR"):
                meeting_id = self.complete()
        self.assertTrue((self.directory / "meetings" / f"{meeting_id}.json").exists())
        self.registry.retry_archives()
        self.assertIsNotNone(self.repository.get_for_user("alice", meeting_id))

    def test_http_history_is_scoped_and_validates_parameters(self):
        meeting_id = self.complete()
        self.complete("bob")
        app = FastAPI()
        app.include_router(meeting_routes.router)
        with patch.object(meeting_routes, "REGISTRY", self.registry), \
             patch("meeting_routes.users.verify_token", side_effect=lambda token: {"sub": token} if token in ("alice", "bob") else None), \
             patch("meeting_routes.users.get_user", side_effect=lambda user_id: {"user_id": user_id}), \
             TestClient(app) as client:
            self.assertEqual(client.get("/meetings").status_code, 401)
            alice = {"Authorization": "Bearer alice"}
            bob = {"Authorization": "Bearer bob"}
            response = client.get("/meetings?q=event", headers=alice)
            self.assertEqual(response.status_code, 200)
            self.assertEqual([m["meeting_id"] for m in response.json()["meetings"]], [meeting_id])
            self.assertEqual(client.get(f"/meetings/{meeting_id}/transcript", headers=alice).status_code, 200)
            self.assertEqual(client.get(f"/meetings/{meeting_id}/transcript", headers=bob).status_code, 404)
            self.assertEqual(client.get("/meetings?limit=0", headers=alice).status_code, 422)
            self.assertEqual(client.get("/meetings/not-a-uuid/transcript", headers=alice).status_code, 404)


if __name__ == "__main__":
    unittest.main()
