import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from meeting_registry import MeetingRegistry
from session import MeetingSession


class Socket:
    def __init__(self):
        self.messages = []

    async def accept(self):
        pass

    async def send_json(self, message):
        self.messages.append(message)


class MeetingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state_dir = directory / "meetings"
        self.transcript_dir = directory / "transcripts"
        self.registry = self.make_registry()
        self.enterContext(patch("session.REGISTRY", self.registry))
        self.enterContext(patch("session.LLMClient"))

    def make_registry(self):
        return MeetingRegistry(self.state_dir, self.transcript_dir)

    async def send(self, session, msg_type, meeting_id, **fields):
        await session._handle_message(json.dumps({
            "type": msg_type, "meeting_id": meeting_id, **fields,
        }))

    async def test_restarts_restore_owner_and_transcript(self):
        meeting_id = str(uuid4())
        segment = {"speaker": "YOU", "start": 1, "end": 2, "text": "First update."}
        async with MeetingSession(Socket(), "owner") as original:
            await self.send(original, "START_MEETING", meeting_id)
            await self.send(original, "SEGMENTS", meeting_id, segments=[segment])

        reloaded = self.make_registry()
        with patch("session.REGISTRY", reloaded):
            async with MeetingSession(Socket(), "owner") as resumed:
                await self.send(resumed, "START_MEETING", meeting_id)
                self.assertTrue(resumed.websocket.messages[-1]["resumed"])
                self.assertEqual(resumed.websocket.messages[-1]["segment_count"], 1)
                await self.send(resumed, "SEGMENTS", meeting_id, segments=[segment])
                self.assertEqual(resumed.state.context.get_recent_conversation(), [segment])
                await self.send(resumed, "END_MEETING", meeting_id)
                self.assertTrue(reloaded.get(meeting_id).ended)

    async def test_only_attached_owner_can_write_or_end_meeting(self):
        meeting_id, other_id = str(uuid4()), str(uuid4())
        async with MeetingSession(Socket(), "owner") as owner:
            await self.send(owner, "START_MEETING", meeting_id)
            async with MeetingSession(Socket(), "other") as other:
                await self.send(other, "START_MEETING", meeting_id)
                self.assertEqual(other.websocket.messages[-1]["type"], "ERROR")
                await self.send(other, "START_MEETING", other_id)
                await self.send(other, "END_MEETING", meeting_id)
                self.assertEqual(other.websocket.messages[-1]["type"], "ERROR")
                self.assertFalse(owner.state.ended)

            await self.send(owner, "SEGMENTS", other_id, segments=[])
            self.assertEqual(owner.websocket.messages[-1]["type"], "ERROR")

    async def test_invalid_id_and_segment_return_errors(self):
        async with MeetingSession(Socket(), "owner") as client:
            await self.send(client, "START_MEETING", "invalid-meeting-id")
            self.assertIsNone(client.state)
            self.assertEqual(client.websocket.messages[-1]["type"], "ERROR")
            self.assertFalse(self.state_dir.exists())

            meeting_id = str(uuid4())
            await self.send(client, "START_MEETING", meeting_id)
            await self.send(client, "SEGMENTS", meeting_id, segments=[{"text": "Incomplete"}])
            self.assertEqual(client.websocket.messages[-1]["type"], "ERROR")
            self.assertEqual(client.state.store.segments, [])

    async def test_help_me_reports_empty_context_and_model_failures(self):
        meeting_id = str(uuid4())
        async with MeetingSession(Socket(), "owner") as client:
            await self.send(client, "START_MEETING", meeting_id)
            await self.send(client, "HELP_ME", meeting_id)
            self.assertIs(client.websocket.messages[-2]["question_detected"], False)
            client.llm.generate_suggestions.assert_not_called()

            segment = {"speaker": "YOU", "start": 0, "end": 2, "text": "Status update."}
            await self.send(client, "SEGMENTS", meeting_id, segments=[segment])
            client.llm.generate_suggestions.side_effect = RuntimeError("Test failure")
            await self.send(client, "HELP_ME", meeting_id)
            self.assertEqual(client.websocket.messages[-2], {
                "type": "SUGGESTION_ERROR", "meeting_id": meeting_id,
            })
            self.assertEqual(client.websocket.messages[-1]["text"], "LISTENING")

    async def test_ownerless_snapshot_is_not_claimed(self):
        meeting_id = str(uuid4())
        state, _ = self.registry.get_or_create(meeting_id, "owner")
        path = Path(state.state_path)
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        del snapshot["owner_user_id"]
        path.write_text(json.dumps(snapshot), encoding="utf-8")

        with patch("session.REGISTRY", self.make_registry()):
            async with MeetingSession(Socket(), "owner") as client:
                await self.send(client, "START_MEETING", meeting_id)
                self.assertIsNone(client.state)
                self.assertEqual(client.websocket.messages[-1]["type"], "ERROR")

    async def test_unreadable_snapshot_is_not_reassigned(self):
        meeting_id = str(uuid4())
        state, _ = self.registry.get_or_create(meeting_id, "owner")
        path = Path(state.state_path)
        path.write_text("{", encoding="utf-8")

        with patch("session.REGISTRY", self.make_registry()):
            async with MeetingSession(Socket(), "other") as client:
                await self.send(client, "START_MEETING", meeting_id)
                self.assertIsNone(client.state)
                self.assertEqual(client.websocket.messages[-1]["type"], "ERROR")
        self.assertEqual(path.read_text(encoding="utf-8"), "{")

    def test_journal_recovers_segments_written_after_state_checkpoint(self):
        meeting_id = str(uuid4())
        state, _ = self.registry.get_or_create(meeting_id, "owner")
        late = {"speaker": "YOU", "start": 400, "end": 401, "text": "Newer."}
        early = {"speaker": "YOU", "start": 1, "end": 2, "text": "Older."}
        state.context.add_segments(state.store.add_segments([late]))
        state.save()
        state.store.add_segments([early])
        with state.store.journal.open("ab") as file:
            file.write(b"[")

        restored = self.make_registry().get(meeting_id)
        self.assertEqual(restored.store.segments, [early, late])
        self.assertEqual(restored.context.get_pending_summary(), [early])
        self.assertEqual(restored.context.get_recent_conversation(), [late])
        self.assertTrue(restored.store.journal.read_bytes().endswith(b"\n"))

    def test_json_transcript_is_imported_when_journal_is_created(self):
        meeting_id = str(uuid4())
        state, _ = self.registry.get_or_create(meeting_id, "owner")
        old = {"speaker": "YOU", "start": 1, "end": 2, "text": "Old line."}
        new = {"speaker": "YOU", "start": 20, "end": 21, "text": "New line."}
        Path(state.store.json_file).write_text(json.dumps({"segments": [old]}), encoding="utf-8")

        restored = self.make_registry().get(meeting_id)
        self.assertEqual(restored.store.segments, [old])
        restored.store.add_segments([new])
        self.assertEqual(self.make_registry().get(meeting_id).store.segments, [old, new])

    def test_transcript_retention_keeps_active_and_unrelated_files(self):
        active_id, ended_id = str(uuid4()), str(uuid4())
        active, _ = self.registry.get_or_create(active_id, "owner")
        ended, _ = self.registry.get_or_create(ended_id, "owner")
        self.registry.end(ended_id, "owner")
        unrelated = self.transcript_dir / "notes.txt"
        past = time.time() - 3600
        for path in (active.store.journal, ended.store.journal, unrelated):
            path.touch()
            os.utime(path, (past, past))

        self.make_registry()
        self.assertTrue(ended.store.journal.exists())
        MeetingRegistry(self.state_dir, self.transcript_dir, transcript_retention=60)
        self.assertFalse(ended.store.journal.exists())
        self.assertTrue(active.store.journal.exists())
        self.assertTrue(unrelated.exists())


if __name__ == "__main__":
    unittest.main()
