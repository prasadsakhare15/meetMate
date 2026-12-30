"""Review and manage action items from completed meetings."""

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from action_store import ActionStore
from meeting_registry import REGISTRY, is_meeting_id
from meeting_routes import current_user

router = APIRouter(prefix="/action-items", tags=["action items"])
Status = Literal["Pending", "In Progress", "Completed"]
User = Annotated[str, Depends(current_user)]


class ActionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: str | None = Field(default=None, min_length=1, max_length=1000)
    assignee: str | None = Field(default=None, max_length=160)
    deadline_text: str | None = Field(default=None, max_length=160)
    due_date: date | None = None
    status: Status | None = None

    @model_validator(mode="after")
    def check_required_values(self):
        if ("description" in self.model_fields_set and not (self.description or "").strip()
                or "status" in self.model_fields_set and self.status is None):
            raise ValueError("Description and status cannot be empty.")
        return self


def require_meeting(user, meeting_id):
    if not is_meeting_id(meeting_id) or not REGISTRY.repository.completed_by_user(user, meeting_id):
        raise HTTPException(status_code=404, detail="Completed meeting not found.")


@router.get("")
def list_actions(user: User, meeting_id: str | None = None, status: Status | None = None,
                 overdue: bool = False, limit: Annotated[int, Query(ge=1, le=100)] = 50,
                 offset: Annotated[int, Query(ge=0)] = 0):
    if meeting_id:
        if not is_meeting_id(meeting_id):
            raise HTTPException(status_code=400, detail="Invalid meeting ID.")
    return {"items": ActionStore(REGISTRY.repository).list_items(user, meeting_id, status, limit, offset, overdue)}


@router.patch("/{item_id}")
def update_action(item_id: str, body: ActionUpdate, user: User):
    item = ActionStore(REGISTRY.repository).update(user, item_id, body.model_dump(mode="json", exclude_unset=True))
    if item is None:
        raise HTTPException(status_code=404, detail="Action item not found.")
    return item


@router.delete("/{item_id}")
def delete_action(item_id: str, user: User):
    if not ActionStore(REGISTRY.repository).delete(user, item_id):
        raise HTTPException(status_code=404, detail="Action item not found.")
    return {"status": "deleted"}


@router.post("/meetings/{meeting_id}/extract")
def extract(meeting_id: str, user: User, request: Request):
    require_meeting(user, meeting_id)
    store = ActionStore(REGISTRY.repository)
    store.enqueue(user, meeting_id)
    return {**store.job_status(user, meeting_id), "worker_available": bool(getattr(request.app.state, "action_worker", None))}


@router.get("/meetings/{meeting_id}/status")
def extraction_status(meeting_id: str, user: User, request: Request):
    require_meeting(user, meeting_id)
    return {**ActionStore(REGISTRY.repository).job_status(user, meeting_id),
            "worker_available": bool(getattr(request.app.state, "action_worker", None))}
