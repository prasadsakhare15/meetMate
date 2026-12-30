"""LangChain adapter for scoped meeting passage retrieval."""

from typing import Any

from langchain_core.callbacks import CallbackManagerForRetrieverRun
from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever


class MeetingRetriever(BaseRetriever):
    knowledge_base: Any
    user_id: str
    meeting_ids: tuple[str, ...] = ()
    all_relevant: bool = False
    limit: int = 5
    before: float | None = None

    def _get_relevant_documents(self, query: str, *, run_manager: CallbackManagerForRetrieverRun):
        hits = self.knowledge_base.search(self.user_id, query, self.meeting_ids,
                                          self.all_relevant, self.limit, self.before)
        return [Document(page_content=hit["text"], metadata={
            key: value for key, value in hit.items() if key != "text"
        }) for hit in hits]
