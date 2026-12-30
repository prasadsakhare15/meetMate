import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

import chat_routes
from meeting_chat import ChatNotFound, ChatUnavailable, MeetingChat, NO_ANSWER
from meeting_registry import MeetingRegistry
from meeting_repository import MeetingRepository


class ChatTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = MeetingRepository(directory / "history.db")
        self.registry = MeetingRegistry(directory / "meetings", directory / "transcripts", repository=self.repo)
        self.llm = Mock()
        self.llm.answer_meeting_question.return_value = {
            "answer": "The team chose SQLite.", "source_ids": ["S1"], "insufficient": False}
        self.chat = MeetingChat(self.registry, None, lambda: self.llm)

    def meeting(self, owner="alice", text="We chose SQLite for the database.", ended=False, setup=None):
        meeting_id = str(uuid4())
        state, _ = self.registry.get_or_create(meeting_id, owner)
        state.setup = setup
        state.store.add_segments([{"speaker": "OTHERS", "start": 12, "end": 17, "text": text}])
        if ended:
            self.registry.end(meeting_id, owner)
        return meeting_id

    def test_current_meeting_returns_timestamped_evidence(self):
        meeting_id = self.meeting()
        result = self.chat.ask("alice", "Which database?", "current", meeting_id)
        self.assertFalse(result["insufficient"])
        self.assertEqual(result["sources"][0]["meeting_id"], meeting_id)
        self.assertEqual(result["sources"][0]["start"], 12)
        self.assertEqual(result["sources"][0]["turns"][0]["speaker"], "OTHERS")
        with self.assertRaises(ChatNotFound):
            self.chat.ask("bob", "Which database?", "current", meeting_id)

    def test_bad_citations_and_missing_evidence(self):
        meeting_id = self.meeting()
        self.llm.answer_meeting_question.return_value = {
            "answer": "Unsupported", "source_ids": ["S999"], "insufficient": False}
        result = self.chat.ask("alice", "Which database?", "current", meeting_id)
        self.assertEqual(result["answer"], NO_ANSWER)
        self.assertEqual(result["sources"], [])
        empty_id = str(uuid4())
        self.registry.get_or_create(empty_id, "alice")
        self.llm.reset_mock()
        result = self.chat.ask("alice", "What happened?", "current", empty_id)
        self.assertTrue(result["insufficient"])
        self.llm.answer_meeting_question.assert_not_called()

    def test_current_history_failure_and_llm_failure(self):
        previous = self.meeting(ended=True)
        current = self.meeting(setup={"history_mode": "selected", "meeting_ids": [previous]})
        result = self.chat.ask("alice", "Which database?", "current", current)
        self.assertTrue(result["warnings"])
        with self.assertRaises(ChatUnavailable):
            self.chat.ask("alice", "Which database?", "selected", meeting_ids=[previous])
        self.llm.answer_meeting_question.side_effect = RuntimeError("offline")
        with self.assertRaises(ChatUnavailable):
            self.chat.ask("alice", "Which database?", "current", current)

    @unittest.skipUnless(importlib.util.find_spec("langchain_core"), "Install RAG dependencies")
    def test_selected_history_and_setup_scope(self):
        first = self.meeting(ended=True)
        other = self.meeting(ended=True, text="Unrelated release.")
        current = self.meeting(setup={"history_mode": "selected", "meeting_ids": [first]})
        base = Mock()
        base.search.return_value = [{"text": "We chose SQLite.", "meeting_id": first,
                                     "meeting_title": "Review", "kind": "transcript", "start": 12, "end": 17}]
        chat = MeetingChat(self.registry, base, lambda: self.llm)
        result = chat.ask("alice", "Which database?", "current", current)
        args = base.search.call_args.args
        self.assertEqual(args[0], "alice")
        self.assertEqual(args[2], (first,))
        self.assertFalse(args[3])
        self.assertNotIn(other, args[2])
        self.assertTrue(result["sources"])
        with self.assertRaises(ChatNotFound):
            chat.ask("bob", "Which database?", "selected", meeting_ids=[first])

    def test_http_validation_and_response(self):
        meeting_id = self.meeting()
        app = FastAPI()
        app.include_router(chat_routes.router)
        with patch.object(chat_routes, "REGISTRY", self.registry), \
             patch.object(chat_routes, "LLMClient", return_value=self.llm), \
             patch("meeting_routes.users.verify_token", side_effect=lambda token: {"sub": token}), \
             patch("meeting_routes.users.get_user", side_effect=lambda user: {"user_id": user}), \
             TestClient(app) as client:
            headers = {"Authorization": "Bearer alice"}
            response = client.post("/meeting-chat/ask", headers=headers,
                json={"question": "Which database?", "scope": "current", "meeting_id": meeting_id})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["sources"][0]["meeting_id"], meeting_id)
            self.assertEqual(client.post("/meeting-chat/ask", headers=headers,
                json={"question": "Why?", "scope": "selected"}).status_code, 422)
            self.assertEqual(client.post("/meeting-chat/ask", headers={"Authorization": "Bearer bob"},
                json={"question": "Why?", "scope": "current", "meeting_id": meeting_id}).status_code, 404)


if __name__ == "__main__":
    unittest.main()
