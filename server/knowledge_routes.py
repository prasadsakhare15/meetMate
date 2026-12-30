"""Inspection and search endpoints for the meeting knowledge base."""

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, model_validator

from meeting_registry import REGISTRY, is_meeting_id
from meeting_routes import current_user
from rag_config import RagConfig
from rag_jobs import RagJobs

router = APIRouter(prefix="/knowledge", tags=["knowledge"])
logger = logging.getLogger(__name__)


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    history_mode: Literal["none", "selected", "all_relevant"] = "none"
    meeting_ids: list[str] = Field(default_factory=list, max_length=50)
    limit: int = Field(default=5, ge=1, le=20)

    @model_validator(mode="after")
    def check_scope(self):
        if not self.query.strip():
            raise ValueError("Enter a query.")
        if self.history_mode == "selected" and not self.meeting_ids:
            raise ValueError("Select at least one meeting.")
        if self.history_mode != "selected" and self.meeting_ids:
            raise ValueError("Meeting IDs require selected history mode.")
        if len(set(self.meeting_ids)) != len(self.meeting_ids):
            raise ValueError("Duplicate meeting IDs are not allowed.")
        return self


class QuestionInput(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=5, ge=1, le=20)

    @model_validator(mode="after")
    def check_query(self):
        if not self.query.strip():
            raise ValueError("Enter a query.")
        return self


def validate_meetings(user_id, meeting_ids):
    for meeting_id in meeting_ids:
        if not is_meeting_id(meeting_id) or not REGISTRY.repository.completed_by_user(user_id, meeting_id):
            raise HTTPException(status_code=404, detail="Meeting not found.")


def get_base(request):
    base = getattr(request.app.state, "knowledge_base", None)
    if base is None:
        raise HTTPException(status_code=503, detail="Meeting knowledge search is not enabled or available.")
    return base


def search_passages(request, user_id, query, meeting_ids, all_relevant, limit, before=None):
    base = get_base(request)
    try:
        from rag_retriever import MeetingRetriever

        retriever = MeetingRetriever(knowledge_base=base, user_id=user_id,
            meeting_ids=tuple(meeting_ids), all_relevant=all_relevant, limit=limit, before=before)
        documents = retriever.invoke(query)
        return {"passages": [{"text": doc.page_content, **doc.metadata} for doc in documents]}
    except Exception as error:
        logger.warning("Knowledge search failed: %s", type(error).__name__)
        raise HTTPException(status_code=503, detail="Knowledge search is temporarily unavailable.") from None


@router.post("/search")
def search(body: SearchRequest, request: Request, user_id: Annotated[str, Depends(current_user)]):
    validate_meetings(user_id, body.meeting_ids)
    return search_passages(request, user_id, body.query, body.meeting_ids,
                           body.history_mode == "all_relevant", body.limit)


@router.post("/meetings/{meeting_id}/search")
def search_meeting(meeting_id: str, body: QuestionInput, request: Request,
                   user_id: Annotated[str, Depends(current_user)]):
    validate_meetings(user_id, [meeting_id])
    return search_passages(request, user_id, body.query, [meeting_id], False, body.limit)


@router.get("/meetings/{meeting_id}/status")
def index_status(meeting_id: str, user_id: Annotated[str, Depends(current_user)]):
    validate_meetings(user_id, [meeting_id])
    config = RagConfig.from_env()
    return {"enabled": config.enabled, **RagJobs(REGISTRY.repository).status(user_id, meeting_id, config.index_key)}


@router.post("/setups/{meeting_id}/search")
def search_setup(meeting_id: str, body: QuestionInput, request: Request,
                 user_id: Annotated[str, Depends(current_user)]):
    if not is_meeting_id(meeting_id):
        raise HTTPException(status_code=404, detail="Meeting setup not found.")
    try:
        setup = REGISTRY.repository.load_setup(user_id, meeting_id)
    except ValueError:
        setup = None
    if setup is None:
        raise HTTPException(status_code=404, detail="Meeting setup not found.")
    state = REGISTRY.get(meeting_id)
    history = REGISTRY.repository.get_for_user(user_id, meeting_id)
    before = state.started_at if state and state.owner_user_id == user_id else (
        history["started_at"] if history else None)
    ids = setup.get("meeting_ids", []) if setup.get("history_mode") == "selected" else []
    validate_meetings(user_id, ids)
    return search_passages(request, user_id, body.query, ids,
                           setup.get("history_mode") == "all_relevant", body.limit, before)
