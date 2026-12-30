"""Index completed meetings and retrieve passages within an explicit scope."""

import logging
import threading

from embedding_service import SentenceEmbeddings
from knowledge_chunks import meeting_chunks
from rag_jobs import RagJobs
from qdrant_store import QdrantStore

logger = logging.getLogger(__name__)


class KnowledgeBase:
    def __init__(self, config, repository, embeddings=None, store=None):
        self.config = config
        self.repository = repository
        self.jobs = RagJobs(repository)
        self.embeddings = embeddings or SentenceEmbeddings(config)
        self.store = store or QdrantStore(config.qdrant_url)

    def process_one(self):
        job = self.jobs.claim(self.config.index_key)
        if job is None:
            return False
        try:
            user, meeting_id, key = job["owner_user_id"], job["meeting_id"], job["index_key"]
            if job["operation"] == "delete":
                self.store.delete_meeting(key, user, meeting_id)
            else:
                meeting = self.repository.get_for_user(user, meeting_id)
                if meeting is None:
                    self.store.delete_meeting(key, user, meeting_id)
                else:
                    # Check Qdrant before loading or downloading the embedding model.
                    self.store.client.get_collections()
                    chunks = meeting_chunks(user, meeting, self.repository.load_setup(user, meeting_id))
                    vectors = self.embeddings.encode([c["text"] for c in chunks]) if chunks else []
                    self.store.replace_meeting(key, user, meeting_id, chunks, vectors)
                    if not self.repository.completed_by_user(user, meeting_id):
                        self.store.delete_meeting(key, user, meeting_id)
            self.jobs.finish(job)
        except Exception as error:
            logger.warning("Knowledge job failed for meeting %s: %s", job["meeting_id"], type(error).__name__)
            self.jobs.finish(job, type(error).__name__)
        return True

    def search(self, user_id, query, meeting_ids=None, all_relevant=False, limit=5, before=None):
        """No history is searched unless the caller explicitly selects a scope."""
        if not all_relevant and not meeting_ids:
            return []
        if all_relevant and meeting_ids:
            raise ValueError("Choose selected meetings or all relevant meetings.")
        if not query.strip() or not 1 <= limit <= 20:
            raise ValueError("A query and a limit between 1 and 20 are required.")
        if not self.store.client.collection_exists(self.store.collection(self.config.index_key)):
            return []
        vector = self.embeddings.encode([query])[0]
        hits = self.store.search(self.config.index_key, user_id, vector,
                                 None if all_relevant else meeting_ids, limit, before)
        ready = {}
        result = []
        for hit in hits:
            meeting_id = hit["meeting_id"]
            if not all_relevant and meeting_id not in meeting_ids:
                continue
            if before is not None and hit["ended_at"] > before:
                continue
            if meeting_id not in ready:
                ready[meeting_id] = (self.repository.completed_by_user(user_id, meeting_id)
                    and self.jobs.ready(meeting_id, self.config.index_key, user_id))
            if ready[meeting_id] and hit["user_id"] == user_id:
                result.append(hit)
        return result


class IndexWorker:
    def __init__(self, knowledge_base):
        self.base = knowledge_base
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="meeting-indexer", daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=5)

    def _run(self):
        seeded = False
        while not self.stop_event.is_set():
            try:
                if not seeded:
                    self.base.jobs.seed(self.base.config.index_key)
                    seeded = True
                if self.base.process_one():
                    continue
            except Exception:
                logger.exception("Meeting index worker failed")
            self.stop_event.wait(2)
