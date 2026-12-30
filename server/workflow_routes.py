"""Run and review meeting intelligence workflows."""

import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from llm_client import LLMClient
from meeting_registry import REGISTRY
from meeting_routes import current_user
from meeting_workflows import Kind, MeetingWorkflows, WorkflowInputError, WorkflowNotFound
from workflow_store import WorkflowStore

router = APIRouter(prefix="/meeting-workflows", tags=["meeting workflows"])
User = Annotated[str, Depends(current_user)]
logger = logging.getLogger(__name__)


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Kind
    meeting_ids: list[UUID] = Field(min_length=1, max_length=5)


class DraftReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: float
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=6000)
    approve: bool = False


@router.post("/run")
def run(body: RunRequest, user: User):
    ids = list(dict.fromkeys(map(str, body.meeting_ids)))
    try:
        return MeetingWorkflows(REGISTRY.repository, LLMClient).run(user, body.kind, ids)
    except WorkflowNotFound as error:
        raise HTTPException(404, str(error)) from None
    except WorkflowInputError as error:
        raise HTTPException(400, str(error)) from None
    except Exception as error:
        logger.warning("Meeting workflow failed: %s", type(error).__name__)
        raise HTTPException(503, "Report generation failed. Check Groq configuration and retry.") from None


@router.get("/dashboard")
def dashboard(user: User):
    return WorkflowStore(REGISTRY.repository).dashboard(user)


@router.get("")
def list_runs(user: User, limit: Annotated[int, Query(ge=1, le=100)] = 30,
              offset: Annotated[int, Query(ge=0)] = 0):
    return {"runs": WorkflowStore(REGISTRY.repository).list(user, limit, offset)}


@router.patch("/{run_id}/draft")
def review(run_id: UUID, body: DraftReview, user: User):
    try:
        result = WorkflowStore(REGISTRY.repository).review(user, str(run_id), body.version,
            {"subject": body.subject, "body": body.body}, body.approve)
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    if result is None:
        raise HTTPException(404, "Email draft not found.")
    return result
