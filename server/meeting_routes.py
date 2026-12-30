"""Read-only endpoints for completed meeting history."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query

import users
from meeting_registry import REGISTRY, is_meeting_id

router = APIRouter(prefix="/meetings", tags=["meetings"])


def current_user(authorization: Annotated[str | None, Header()] = None):
    scheme, _, token = (authorization or "").partition(" ")
    payload = users.verify_token(token) if scheme.lower() == "bearer" else None
    user = users.get_user(payload["sub"]) if payload and payload.get("sub") else None
    if user is None:
        raise HTTPException(status_code=401, detail="Sign in required.")
    return user["user_id"]


@router.get("")
def list_meetings(
    user_id: Annotated[str, Depends(current_user)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    q: Annotated[str, Query(max_length=200)] = "",
):
    REGISTRY.retry_archives()
    return {"meetings": REGISTRY.repository.list_for_user(user_id, limit, offset, q.strip())}


@router.get("/{meeting_id}/transcript")
def meeting_transcript(meeting_id: str, user_id: Annotated[str, Depends(current_user)]):
    if not is_meeting_id(meeting_id):
        raise HTTPException(status_code=404, detail="Meeting not found.")
    REGISTRY.retry_archives()
    meeting = REGISTRY.repository.get_for_user(user_id, meeting_id)
    if meeting is None:
        raise HTTPException(status_code=404, detail="Meeting not found.")
    return meeting
