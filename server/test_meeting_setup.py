import base64
import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

import setup_routes
from meeting_registry import MeetingRegistry
from meeting_repository import MeetingRepository
from session import MeetingSession


def encoded(data):
    return base64.b64encode(data).decode("ascii")


def sample_pdf():
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=300)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})
    })
    content = DecodedStreamObject()
    content.set_data(b"BT /F1 12 Tf 20 100 Td (Project roadmap) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(content)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


class Socket:
    async def accept(self):
        pass

    async def send_json(self, message):
        pass


class SetupTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = MeetingRepository(directory / "history.db")
        self.registry = MeetingRegistry(directory / "meetings", directory / "transcripts", repository=self.repo)
        self.enterContext(patch.object(setup_routes, "REGISTRY", self.registry))
        self.enterContext(patch("session.REGISTRY", self.registry))
        self.enterContext(patch("session.LLMClient"))
        self.enterContext(patch("meeting_routes.users.verify_token", side_effect=lambda token: {"sub": token}))
        self.enterContext(patch("meeting_routes.users.get_user", side_effect=lambda user: {"user_id": user}))
        app = FastAPI()
        app.include_router(setup_routes.router)
        self.client = self.enterContext(TestClient(app))
        self.headers = {"Authorization": "Bearer alice"}

    def test_documents_draft_and_live_context(self):
        import asyncio

        meeting_id = str(uuid4())
        body = {"title": "Roadmap review", "objectives": "Agree on milestones",
                "documents": [{"name": "plan.txt", "data_base64": encoded(b"Budget 42")},
                              {"name": "plan.pdf", "data_base64": encoded(sample_pdf())}]}
        response = self.client.put(f"/meeting-setups/{meeting_id}", json=body, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        draft = self.client.get(f"/meeting-setups/{meeting_id}", headers=self.headers).json()["context"]
        self.assertEqual(len(draft["documents"]), 2)
        self.assertIn("Project roadmap", self.repo.load_setup("alice", meeting_id)["documents"][1]["text"])
        self.assertEqual(self.client.get("/meeting-setups", headers=self.headers).json()["setups"][0]["meeting_id"], meeting_id)
        self.assertEqual(self.client.get(f"/meeting-setups/{meeting_id}", headers={"Authorization": "Bearer bob"}).status_code, 404)
        body["documents"] = []
        body["existing_documents"] = ["plan.txt", "plan.pdf"]
        self.assertEqual(self.client.put(f"/meeting-setups/{meeting_id}", json=body, headers=self.headers).status_code, 200)

        async def run():
            async with MeetingSession(Socket(), "alice") as session:
                await session._handle_message(json.dumps({"type": "START_MEETING", "meeting_id": meeting_id}))
                self.assertIn("Agree on milestones", session._build_context())
                self.assertIn("Budget 42", session._build_context())
                self.registry.end(meeting_id, "alice")

        asyncio.run(run())
        self.assertEqual(self.repo.get_for_user("alice", meeting_id)["title"], "Roadmap review")
        self.assertEqual(self.client.put(f"/meeting-setups/{meeting_id}", json=body, headers=self.headers).status_code, 409)

    def test_selection_and_invalid_documents(self):
        previous_id = str(uuid4())
        state, _ = self.registry.get_or_create(previous_id, "bob")
        self.registry.end(previous_id, "bob")
        meeting_id = str(uuid4())
        path = f"/meeting-setups/{meeting_id}"
        response = self.client.put(path, json={"history_mode": "selected", "meeting_ids": [previous_id]}, headers=self.headers)
        self.assertEqual(response.status_code, 404)
        response = self.client.put(path, json={"history_mode": "none", "meeting_ids": [previous_id]}, headers=self.headers)
        self.assertEqual(response.status_code, 422)
        response = self.client.put(path, json={"documents": [{"name": "bad.pdf", "data_base64": encoded(b"not a pdf")}]}, headers=self.headers)
        self.assertEqual(response.status_code, 400)
        response = self.client.put(path, json={"history_mode": "all_relevant"}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.repo.load_setup("alice", meeting_id)["meeting_ids"], [])


if __name__ == "__main__":
    unittest.main()
