import importlib.util
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from knowledge_chunks import meeting_chunks
from meeting_registry import MeetingRegistry
from meeting_repository import MeetingRepository
from rag_config import RagConfig
from rag_jobs import RagJobs

RAG_INSTALLED = all(importlib.util.find_spec(name) for name in ("qdrant_client", "langchain_core"))


class FakeEmbeddings:
    def encode(self, texts):
        return [[1.0, 0.1] if "alpha" in text.lower() else [0.1, 1.0] for text in texts]


class ChunkTests(unittest.TestCase):
    def test_chunks_preserve_turns_and_document_references(self):
        meeting = {"meeting_id": "meeting", "title": "Review", "started_at": 100, "ended_at": 200,
                   "segments": [{"speaker": "YOU", "start": 1, "end": 3, "text": "alpha " * 400},
                                {"speaker": "OTHERS", "start": 4, "end": 6, "text": "Decision made"}]}
        setup = {"documents": [{"name": "plan.txt", "text": "roadmap " * 400}]}
        chunks = meeting_chunks("alice", meeting, setup)
        self.assertEqual(chunks, meeting_chunks("alice", meeting, setup))
        self.assertEqual(len({chunk["id"] for chunk in chunks}), len(chunks))
        self.assertEqual(chunks[0]["metadata"]["turns"][0], {"speaker": "YOU", "start": 1, "end": 3})
        self.assertTrue(any(c["metadata"].get("document_name") == "plan.txt" for c in chunks))
        self.assertTrue(all(c["metadata"]["meeting_id"] == "meeting" for c in chunks))


@unittest.skipUnless(RAG_INSTALLED, "Install requirements-rag.txt for Qdrant and LangChain tests")
class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        from qdrant_client import QdrantClient
        from qdrant_store import QdrantStore
        from knowledge_base import KnowledgeBase

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = MeetingRepository(directory / "history.db")
        self.registry = MeetingRegistry(directory / "meetings", directory / "transcripts", repository=self.repo)
        self.config = replace(RagConfig.from_env(), enabled=True)
        self.client = QdrantClient(":memory:")
        self.addCleanup(self.client.close)
        self.base = KnowledgeBase(self.config, self.repo, FakeEmbeddings(), QdrantStore(client=self.client))

    def complete(self, owner, text, setup=None):
        meeting_id = str(uuid4())
        if setup:
            self.repo.save_setup(owner, meeting_id, setup)
        state, _ = self.registry.get_or_create(meeting_id, owner)
        state.setup = setup
        state.store.add_segments([{"speaker": "OTHERS", "start": 10, "end": 15, "text": text}])
        self.registry.end(meeting_id, owner)
        return meeting_id

    def drain(self):
        while self.base.process_one():
            pass

    def test_scope_and_langchain_retrieval(self):
        from rag_retriever import MeetingRetriever

        first = self.complete("alice", "alpha architecture", {"documents": [{"name": "plan.txt", "text": "alpha plan"}]})
        second = self.complete("alice", "beta release")
        other = self.complete("bob", "alpha private")
        self.assertEqual(self.base.search("alice", "alpha", [first]), [])
        self.drain()
        self.assertEqual(self.base.search("alice", "alpha"), [])
        selected = self.base.search("alice", "alpha", [first, other], limit=20)
        self.assertEqual({hit["meeting_id"] for hit in selected}, {first})
        all_hits = self.base.search("alice", "alpha", all_relevant=True, limit=20)
        self.assertEqual({hit["meeting_id"] for hit in all_hits}, {first, second})
        docs = MeetingRetriever(knowledge_base=self.base, user_id="alice", meeting_ids=(first,)).invoke("alpha")
        self.assertTrue(docs[0].metadata["meeting_id"] == first)
        self.assertTrue(any("turns" in doc.metadata for doc in docs))
        self.assertTrue(any(doc.metadata.get("document_name") == "plan.txt" for doc in docs))

    def test_retry_and_retention_removes_vectors(self):
        meeting_id = self.complete("alice", "alpha decision")
        with patch.object(self.client, "get_collections", side_effect=RuntimeError("offline")):
            self.assertTrue(self.base.process_one())
        self.assertEqual(self.base.jobs.status("alice", meeting_id, self.config.index_key)["status"], "retry")
        connection = self.repo._connect()
        try:
            with connection:
                connection.execute("UPDATE rag_jobs SET available_at = 0")
        finally:
            connection.close()
        self.drain()
        self.assertTrue(self.base.jobs.ready(meeting_id, self.config.index_key, "alice"))
        self.repo.expire_before(10**12)
        self.assertEqual(self.base.search("alice", "alpha", [meeting_id]), [])
        self.drain()
        self.assertEqual(self.base.store.search(self.config.index_key, "alice", [1.0, 0.1], [meeting_id], 5), [])

    def test_seed_is_idempotent_and_before_filters_history(self):
        meeting_id = self.complete("alice", "alpha decision")
        self.base.jobs.seed(self.config.index_key)
        self.base.jobs.seed(self.config.index_key)
        self.drain()
        self.assertTrue(self.base.jobs.ready(meeting_id, self.config.index_key, "alice"))
        self.assertEqual(self.base.search("alice", "alpha", all_relevant=True, before=0), [])

    def test_api_obeys_saved_setup_and_returns_references(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import knowledge_routes

        first = self.complete("alice", "alpha architecture")
        self.complete("bob", "alpha private")
        current = self.complete("alice", "alpha current", {"history_mode": "selected", "meeting_ids": [first]})
        self.drain()
        app = FastAPI()
        app.include_router(knowledge_routes.router)
        app.state.knowledge_base = self.base
        with patch.object(knowledge_routes, "REGISTRY", self.registry), \
             patch("meeting_routes.users.verify_token", side_effect=lambda token: {"sub": token}), \
             patch("meeting_routes.users.get_user", side_effect=lambda user: {"user_id": user}), \
             TestClient(app) as client:
            headers = {"Authorization": "Bearer alice"}
            response = client.post(f"/knowledge/setups/{current}/search", headers=headers, json={"query": "alpha"})
            self.assertEqual(response.status_code, 200, response.text)
            hits = response.json()["passages"]
            self.assertEqual({hit["meeting_id"] for hit in hits}, {first})
            self.assertEqual(hits[0]["turns"][0]["speaker"], "OTHERS")
            self.assertEqual(client.post("/knowledge/search", headers=headers,
                json={"query": "alpha", "history_mode": "selected", "meeting_ids": [str(uuid4())]}).status_code, 404)
            self.assertEqual(client.post(f"/knowledge/setups/{current}/search",
                headers={"Authorization": "Bearer bob"}, json={"query": "alpha"}).status_code, 404)
            status = client.get(f"/knowledge/meetings/{first}/status", headers=headers)
            self.assertEqual(status.json()["status"], "done")

    @unittest.skipUnless(os.getenv("RAG_REAL_MODEL_TEST") == "1", "Optional model download test")
    def test_real_sentence_embeddings(self):
        from embedding_service import SentenceEmbeddings

        self.base.embeddings = SentenceEmbeddings(self.config)
        database = self.complete("alice", "The team selected PostgreSQL as the database.")
        self.complete("alice", "The marketing team scheduled the launch campaign.")
        self.drain()
        hits = self.base.search("alice", "Which database did the team select?", all_relevant=True)
        self.assertEqual(hits[0]["meeting_id"], database)
        self.assertGreater(hits[0]["score"], hits[1]["score"])


if __name__ == "__main__":
    unittest.main()
