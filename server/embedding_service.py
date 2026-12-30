"""Lazy CPU embeddings, shared by indexing and search."""

import threading


class SentenceEmbeddings:
    def __init__(self, config):
        self.config = config
        self._model = None
        self._lock = threading.Lock()

    def _load(self):
        if self._model is None:
            import torch
            from sentence_transformers import SentenceTransformer

            torch.set_num_threads(self.config.cpu_threads)
            kwargs = {"device": "cpu"}
            if self.config.revision:
                kwargs["revision"] = self.config.revision
            self._model = SentenceTransformer(self.config.model, **kwargs)
        return self._model

    def encode(self, texts):
        with self._lock:
            model = self._load()
            return model.encode(texts, normalize_embeddings=True,
                                show_progress_bar=False, batch_size=32).tolist()
