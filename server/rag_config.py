"""Configuration shared by the durable index queue and the RAG service."""

import hashlib
import os
from dataclasses import dataclass


def _cpu_threads():
    try:
        return max(1, int(os.getenv("RAG_CPU_THREADS", "2")))
    except ValueError:
        return 2


@dataclass(frozen=True)
class RagConfig:
    enabled: bool
    qdrant_url: str
    model: str
    revision: str | None
    collection_prefix: str
    cpu_threads: int = 2

    @classmethod
    def from_env(cls):
        return cls(
            enabled=os.getenv("RAG_ENABLED", "0").lower() in ("1", "true", "yes"),
            qdrant_url=os.getenv("QDRANT_URL", "http://127.0.0.1:6333"),
            model=os.getenv("RAG_EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2"),
            revision=os.getenv("RAG_MODEL_REVISION") or None,
            collection_prefix="meetmate_chunks",
            cpu_threads=_cpu_threads(),
        )

    @property
    def index_key(self):
        # Change the version when chunking or payload semantics change.
        identity = f"chunks-v1|{self.model}|{self.revision or ''}"
        return hashlib.sha256(identity.encode()).hexdigest()[:16]

    @property
    def collection(self):
        return f"{self.collection_prefix}_{self.index_key}"
