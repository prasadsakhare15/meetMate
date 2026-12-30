"""Grounded meeting chat using live context and scoped historical passages."""

import logging
import re
import time

from pydantic import BaseModel, ConfigDict, Field

from knowledge_chunks import meeting_chunks
from meeting_registry import is_meeting_id
from meeting_repository import default_title

logger = logging.getLogger(__name__)
NO_ANSWER = "I couldn’t find enough evidence to answer that question."
STOP_WORDS = set("the a an is are was were did do does we our about what which who how when why to of in for on and it this that have has".split())


class ChatUnavailable(Exception):
    pass


class ChatNotFound(Exception):
    pass


class ChatAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: str = Field(min_length=1, max_length=4000)
    source_ids: list[str] = Field(max_length=10)
    insufficient: bool


def _terms(text):
    return set(re.findall(r"\w+", text.lower())) - STOP_WORDS


def _current_passages(meeting, setup, query):
    chunks = meeting_chunks(meeting["owner_user_id"], meeting, setup)
    terms = _terms(query)
    scored = sorted(enumerate(chunks), key=lambda pair: (
        len(terms & _terms(pair[1]["text"])), pair[0]), reverse=True)
    results = [{"text": chunk["text"], **chunk["metadata"]} for _, chunk in scored[:5]]
    notes = [f"{key}: {setup[key]}" for key in ("objectives", "agenda", "project", "notes")
             if setup and setup.get(key)]
    if notes:
        results.insert(0, {"text": "\n".join(notes)[:8000], "kind": "setup",
                           "meeting_id": meeting["meeting_id"], "meeting_title": meeting["title"]})
    return results


class MeetingChat:
    def __init__(self, registry, knowledge_base, llm_factory):
        self.registry = registry
        self.repo = registry.repository
        self.base = knowledge_base
        self.llm_factory = llm_factory

    def _current(self, user, meeting_id):
        if not is_meeting_id(meeting_id):
            raise ChatNotFound("Meeting not found.")
        state = self.registry.get(meeting_id)
        if state and state.owner_user_id == user:
            setup = state.setup or {}
            return {"meeting_id": meeting_id, "owner_user_id": user,
                    "title": setup.get("title") or default_title(state.started_at),
                    "started_at": state.started_at, "ended_at": state.ended_at or time.time(),
                    "segments": list(state.store.segments)}, setup
        meeting = self.repo.get_for_user(user, meeting_id)
        if meeting is None:
            raise ChatNotFound("Meeting not found.")
        meeting["owner_user_id"] = user
        return meeting, self.repo.load_setup(user, meeting_id) or {}

    def _history(self, user, query, ids, all_relevant, before):
        if not ids and not all_relevant:
            return []
        for meeting_id in ids:
            if not is_meeting_id(meeting_id) or not self.repo.completed_by_user(user, meeting_id):
                raise ChatNotFound("A selected meeting was not found.")
        if self.base is None:
            raise ChatUnavailable("Historical search is unavailable. Enable RAG and check Qdrant.")
        try:
            from rag_retriever import MeetingRetriever

            docs = MeetingRetriever(knowledge_base=self.base, user_id=user, meeting_ids=tuple(ids),
                all_relevant=all_relevant, limit=5, before=before).invoke(query)
            return [{"text": doc.page_content, **doc.metadata} for doc in docs]
        except Exception as error:
            logger.warning("Chat retrieval failed: %s", type(error).__name__)
            raise ChatUnavailable("Historical search is temporarily unavailable.") from None

    def ask(self, user, question, scope, meeting_id=None, meeting_ids=(), turns=()):
        query = "\n".join([question] + [turn["question"] for turn in turns[-2:]])[:2000]
        passages, warnings = [], []
        if scope == "current":
            meeting, setup = self._current(user, meeting_id)
            passages.extend(_current_passages(meeting, setup, query))
            mode = setup.get("history_mode", "none")
            ids = setup.get("meeting_ids", []) if mode == "selected" else []
            try:
                passages.extend(self._history(user, query, ids, mode == "all_relevant", meeting["started_at"]))
            except (ChatUnavailable, ChatNotFound) as error:
                warnings.append(str(error))
        else:
            passages.extend(self._history(user, query, meeting_ids, scope == "all_relevant", None))

        evidence = []
        for passage in passages[:10]:
            reference = {key: passage[key] for key in ("meeting_id", "meeting_title", "kind", "start", "end",
                         "turns", "document_name") if key in passage}
            evidence.append({"source_id": f"S{len(evidence) + 1}", "text": passage["text"][:2000], **reference})
        if not evidence:
            return {"answer": NO_ANSWER, "sources": [], "insufficient": True, "warnings": warnings}
        try:
            result = ChatAnswer.model_validate(self.llm_factory().answer_meeting_question(question, evidence, turns))
        except Exception as error:
            logger.warning("Meeting chat failed: %s", type(error).__name__)
            raise ChatUnavailable("The AI response could not be generated. Please retry.") from None
        sources = {item["source_id"]: item for item in evidence}
        ids = list(dict.fromkeys(result.source_ids))
        if any(source_id not in sources for source_id in ids) or not ids:
            return {"answer": NO_ANSWER, "sources": [], "insufficient": True, "warnings": warnings}
        return {"answer": result.answer, "sources": [sources[source_id] for source_id in ids],
                "insufficient": result.insufficient, "warnings": warnings}
