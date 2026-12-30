"""Run an isolated synthetic meeting through indexing and optional live Groq calls."""

import argparse
import tempfile
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from action_extraction import ActionWorker
from action_store import ActionStore
from llm_client import LLMClient
from meeting_chat import MeetingChat
from meeting_registry import MeetingRegistry
from meeting_repository import MeetingRepository
from meeting_workflows import MeetingWorkflows
from rag_config import RagConfig


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-groq", action="store_true", help="Send synthetic transcripts to Groq")
    args = parser.parse_args()

    from qdrant_client import QdrantClient
    from knowledge_base import KnowledgeBase
    from qdrant_store import QdrantStore

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        repo = MeetingRepository(root / "history.db")
        registry = MeetingRegistry(root / "meetings", root / "transcripts", repository=repo)
        ids = []
        for text in (
            "We selected SQLite for the prototype database. Alex will write the migration guide by 2027-01-15.",
            "The database prototype is complete. Priya will review the API documentation by 2027-01-22.",
        ):
            meeting_id = str(uuid4())
            state, _ = registry.get_or_create(meeting_id, "smoke-user")
            state.store.add_segments([{"speaker": "OTHERS", "start": 10, "end": 20, "text": text}])
            registry.end(meeting_id, "smoke-user")
            ids.append(meeting_id)

        client = QdrantClient(":memory:")
        try:
            config = replace(RagConfig.from_env(), enabled=True)
            base = KnowledgeBase(config, repo, store=QdrantStore(client=client))
            while base.process_one():
                pass
            assert all(base.jobs.ready(mid, config.index_key, "smoke-user") for mid in ids), "Indexing failed"
            hits = base.search("smoke-user", "Which database did we select?", [ids[0]])
            assert hits and hits[0]["meeting_id"] == ids[0], "Retrieval failed"
            assert not base.search("other-user", "database", [ids[0]]), "Scope mismatch"
            print("PASS: real embeddings, in-memory Qdrant indexing and scoped retrieval", flush=True)

            if args.live_groq:
                chat = MeetingChat(registry, base, LLMClient)
                answer = chat.ask("smoke-user", "Which database did we select?", "selected", meeting_ids=[ids[0]])
                assert answer["sources"] and not answer["insufficient"], "Chat did not cite evidence"
                print("PASS: live Groq meeting chat with sources", flush=True)
                worker = ActionWorker(repo, LLMClient)
                while worker.process_one():
                    pass
                assert ActionStore(repo).list_items("smoke-user"), "Action extraction produced no tasks"
                print("PASS: live Groq action extraction", flush=True)
                report = MeetingWorkflows(repo, LLMClient).run("smoke-user", "follow_up_email", ids)
                assert report["status"] == "draft" and report["result"]["sources"], "Draft generation failed"
                print("PASS: live Groq workflow and saved email draft", flush=True)
        finally:
            client.close()


if __name__ == "__main__":
    main()
