"""Qdrant storage for versioned meeting chunks."""

from qdrant_client import QdrantClient, models


class QdrantStore:
    def __init__(self, url=None, client=None):
        self.client = client or QdrantClient(url=url, timeout=5, check_compatibility=False)

    @staticmethod
    def collection(index_key):
        return f"meetmate_chunks_{index_key}"

    @staticmethod
    def scope_filter(user_id, meeting_ids=None, before=None):
        conditions = [models.FieldCondition(key="user_id", match=models.MatchValue(value=user_id))]
        if meeting_ids is not None:
            conditions.append(models.FieldCondition(key="meeting_id", match=models.MatchAny(any=list(meeting_ids))))
        if before is not None:
            conditions.append(models.FieldCondition(key="ended_at", range=models.Range(lte=before)))
        return models.Filter(must=conditions)

    def delete_meeting(self, index_key, user_id, meeting_id):
        collection = self.collection(index_key)
        if self.client.collection_exists(collection):
            self.client.delete(collection_name=collection, points_selector=models.FilterSelector(
                filter=self.scope_filter(user_id, [meeting_id])), wait=True)

    def replace_meeting(self, index_key, user_id, meeting_id, chunks, vectors):
        if len(chunks) != len(vectors):
            raise ValueError("Embedding count does not match chunk count.")
        if not chunks:
            self.delete_meeting(index_key, user_id, meeting_id)
            return
        collection = self.collection(index_key)
        if not self.client.collection_exists(collection):
            self.client.create_collection(collection_name=collection, vectors_config=models.VectorParams(
                size=len(vectors[0]), distance=models.Distance.COSINE))
        self.delete_meeting(index_key, user_id, meeting_id)
        for start in range(0, len(chunks), 64):
            points = [models.PointStruct(id=chunk["id"], vector=vector,
                      payload={**chunk["metadata"], "text": chunk["text"]})
                      for chunk, vector in zip(chunks[start:start + 64], vectors[start:start + 64])]
            self.client.upsert(collection_name=collection, points=points, wait=True)

    def search(self, index_key, user_id, vector, meeting_ids, limit, before=None):
        collection = self.collection(index_key)
        if not self.client.collection_exists(collection):
            return []
        result = self.client.query_points(collection_name=collection, query=vector,
            query_filter=self.scope_filter(user_id, meeting_ids, before), limit=limit, with_payload=True)
        return [{**point.payload, "score": point.score, "chunk_id": str(point.id)} for point in result.points]
