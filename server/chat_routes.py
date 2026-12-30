"""Question answering for the current meeting or explicitly chosen history."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, model_validator

from llm_client import LLMClient
from meeting_chat import ChatNotFound, ChatUnavailable, MeetingChat
from meeting_registry import REGISTRY
from meeting_routes import current_user

router = APIRouter(prefix="/meeting-chat", tags=["meeting chat"])


class ChatTurn(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    answer: str = Field(min_length=1, max_length=4000)


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    scope: Literal["current", "selected", "all_relevant"] = "current"
    meeting_id: str | None = None
    meeting_ids: list[str] = Field(default_factory=list, max_length=50)
    turns: list[ChatTurn] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def check_scope(self):
        if not self.question.strip():
            raise ValueError("Enter a question.")
        if self.scope == "current" and (not self.meeting_id or self.meeting_ids):
            raise ValueError("Current scope requires a meeting ID only.")
        if self.scope != "current" and self.meeting_id:
            raise ValueError("Meeting ID requires current scope.")
        if self.scope == "selected" and not self.meeting_ids:
            raise ValueError("Select at least one meeting.")
        if self.scope == "all_relevant" and self.meeting_ids:
            raise ValueError("Meeting IDs require selected scope.")
        if len(set(self.meeting_ids)) != len(self.meeting_ids):
            raise ValueError("Duplicate meeting IDs are not allowed.")
        return self


@router.post("/ask")
def ask(body: ChatRequest, request: Request, user_id: Annotated[str, Depends(current_user)]):
    chat = MeetingChat(REGISTRY, getattr(request.app.state, "knowledge_base", None), LLMClient)
    try:
        return chat.ask(user_id, body.question, body.scope, body.meeting_id, body.meeting_ids,
                        [turn.model_dump() for turn in body.turns])
    except ChatNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from None
    except ChatUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error)) from None
