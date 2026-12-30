import base64
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import auth_client
from main import MeetingAgent


class SetupBridgeTests(unittest.TestCase):
    def test_save_encodes_selected_file_and_returns_setup_id(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "agenda.txt"
            path.write_text("Review milestones", encoding="utf-8")
            agent = MeetingAgent.__new__(MeetingAgent)
            agent.authenticated = True
            agent.cloud_client = SimpleNamespace(token="token")
            agent._send_to_ui = Mock()
            with patch("auth_client.authorized_request", return_value={"meeting_id": "id", "documents": []}) as request:
                agent._setup_request({"type": "SAVE_SETUP", "context": {"title": "Review"}, "paths": [str(path)]}, "token")
            route, token, method, body = request.call_args.args
            self.assertTrue(route.startswith("/meeting-setups/"))
            self.assertEqual((token, method), ("token", "PUT"))
            self.assertEqual(base64.b64decode(body["documents"][0]["data_base64"]), b"Review milestones")
            self.assertTrue(agent._send_to_ui.call_args.args[0]["ok"])

    def test_rejects_unsupported_documents(self):
        with self.assertRaises(auth_client.AuthError):
            auth_client.read_context_documents(["notes.docx"])

    def test_history_list_preserves_offset(self):
        agent = MeetingAgent.__new__(MeetingAgent)
        agent.authenticated = True
        agent.cloud_client = SimpleNamespace(token="token")
        agent._send_to_ui = Mock()
        with patch("auth_client.authorized_request", return_value={"meetings": []}) as request:
            agent._setup_request({"type": "LIST_MEETINGS", "offset": 100}, "token")
        self.assertEqual(request.call_args.args[0], "/meetings?limit=100&offset=100")
        self.assertEqual(agent._send_to_ui.call_args.args[0]["offset"], 100)

    def test_chat_forwards_current_meeting_and_turns(self):
        agent = MeetingAgent.__new__(MeetingAgent)
        agent.authenticated = True
        agent.cloud_client = SimpleNamespace(token="token")
        agent._send_to_ui = Mock()
        message = {"request_id": 3, "scope": "current", "question": "Which database?",
                   "turns": [{"question": "What was decided?", "answer": "SQLite"}]}
        with patch("auth_client.authorized_request", return_value={"answer": "SQLite", "sources": []}) as request:
            agent._chat_request(message, "token", "meeting-id")
        self.assertEqual(request.call_args.args[3]["meeting_id"], "meeting-id")
        self.assertEqual(request.call_args.args[3]["turns"], message["turns"])
        self.assertEqual(agent._send_to_ui.call_args.args[0]["request_id"], 3)

    def test_chat_without_active_meeting_reports_error(self):
        agent = MeetingAgent.__new__(MeetingAgent)
        agent.authenticated = True
        agent.cloud_client = SimpleNamespace(token="token")
        agent._send_to_ui = Mock()
        agent._chat_request({"scope": "current", "request_id": 4}, "token", None)
        self.assertFalse(agent._send_to_ui.call_args.args[0]["ok"])

    def test_action_update_forwards_fields(self):
        agent = MeetingAgent.__new__(MeetingAgent)
        agent.authenticated = True
        agent.cloud_client = SimpleNamespace(token="token")
        agent._send_to_ui = Mock()
        item_id = "12345678-1234-1234-1234-123456789012"
        with patch("auth_client.authorized_request", return_value={"id": item_id}) as request:
            agent._action_request({"operation": "update", "request_id": 8, "item_id": item_id,
                                   "changes": {"status": "Completed"}}, "token")
        self.assertEqual(request.call_args.args, (f"/action-items/{item_id}", "token", "PATCH", {"status": "Completed"}))
        self.assertEqual(agent._send_to_ui.call_args.args[0]["request_id"], 8)

    def test_workflow_run_forwards_selection(self):
        agent = MeetingAgent.__new__(MeetingAgent)
        agent.authenticated = True
        agent.cloud_client = SimpleNamespace(token="token")
        agent._send_to_ui = Mock()
        with patch("auth_client.authorized_request", return_value={"id": "run"}) as request:
            agent._workflow_request({"operation": "run", "request_id": 9, "kind": "progress",
                                     "meeting_ids": ["meeting"]}, "token")
        self.assertEqual(request.call_args.args,
                         ("/meeting-workflows/run", "token", "POST", {"kind": "progress", "meeting_ids": ["meeting"]}))
        self.assertEqual(agent._send_to_ui.call_args.args[0]["request_id"], 9)


if __name__ == "__main__":
    unittest.main()
