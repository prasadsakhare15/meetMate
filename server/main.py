import os
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

import users
from auth import get_verified_user_id
from meeting_routes import router as meeting_router
from knowledge_routes import router as knowledge_router
from chat_routes import router as chat_router
from action_routes import router as action_router
from workflow_routes import router as workflow_router
from action_extraction import ActionWorker
from llm_client import LLMClient
from meeting_registry import REGISTRY
from rag_config import RagConfig
from setup_routes import router as setup_router
from session import MeetingSession

load_dotenv(Path(__file__).resolve().parent / ".env")

@asynccontextmanager
async def lifespan(app):
    config = RagConfig.from_env()
    app.state.knowledge_base = None
    worker = None
    app.state.action_worker = None
    if (os.getenv("ACTION_ITEMS_ENABLED", "1").lower() in ("1", "true", "yes")
            and os.getenv("GROQ_API_KEY")):
        app.state.action_worker = ActionWorker(REGISTRY.repository, LLMClient)
        app.state.action_worker.start()
    if config.enabled:
        try:
            from knowledge_base import IndexWorker, KnowledgeBase

            app.state.knowledge_base = KnowledgeBase(config, REGISTRY.repository)
            worker = IndexWorker(app.state.knowledge_base)
            worker.start()
        except Exception:
            app.state.knowledge_base = None
            logging.getLogger(__name__).exception("Knowledge search could not start; check requirements-rag.txt and configuration")
    try:
        yield
    finally:
        if worker is not None:
            worker.stop()
        if app.state.action_worker is not None:
            app.state.action_worker.stop()


app = FastAPI(
    title="Meeting Assistant Cloud",
    description="Cloud backend for meeting context, transcripts, and LLM suggestions.",
    version="2.0.0",
    lifespan=lifespan,
)
app.include_router(meeting_router)
app.include_router(setup_router)
app.include_router(knowledge_router)
app.include_router(chat_router)
app.include_router(action_router)
app.include_router(workflow_router)




@app.get("/health")
async def health():
    return {"status": "ok"}


# =================================================
# AUTH
# =================================================

class RegisterRequest(BaseModel):
    username: str
    password: str


class LoginRequest(BaseModel):
    username: str
    password: str


class UpdatePasswordRequest(BaseModel):
    username: str
    old_password: str
    new_password: str


class TokenResponse(BaseModel):
    token: str
    expires_at: str
    user_id: str
    username: str


@app.post("/auth/register", response_model=TokenResponse)
async def auth_register(body: RegisterRequest):
    """Create an account and immediately return a token."""

    try:
        user_id = users.register(body.username, body.password)
    except users.UsernameTakenError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    token, _, expires_at = users.create_access_token(user_id)
    user = users.get_user(user_id)

    return TokenResponse(
        token=token,
        expires_at=expires_at.isoformat(),
        user_id=user_id,
        username=user["username"],
    )


@app.post("/auth/login", response_model=TokenResponse)
async def auth_login(body: LoginRequest):
    """Exchange credentials for a 12-hour token."""

    user_id = users.authenticate(body.username, body.password)

    if user_id is None:
        raise HTTPException(status_code=401, detail="Invalid username or password.")

    token, _, expires_at = users.create_access_token(user_id)
    user = users.get_user(user_id)

    return TokenResponse(
        token=token,
        expires_at=expires_at.isoformat(),
        user_id=user_id,
        username=user["username"],
    )


@app.post("/auth/update-password")
async def auth_update_password(body: UpdatePasswordRequest):
    """Change user password, requires old password."""
    user_id = users.authenticate(body.username, body.old_password)
    
    if user_id is None:
        raise HTTPException(status_code=401, detail="Invalid username or current password.")
        
    try:
        users.update_password(body.username, body.new_password)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
        
    return {"status": "ok"}


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    user_id = await get_verified_user_id(websocket)
    if user_id is None:
        # get_verified_user_id closed the socket with 4401; just return.
        return

    session = MeetingSession(websocket, user_id)

    try:
        async with session:
            await session.run()
    except WebSocketDisconnect:
        pass


def main():
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8080"))

    print(f"Meeting Assistant cloud server on ws://{host}:{port}/ws")

    uvicorn.run(
        "main:app",
        host=host,
        port=port,
        reload=False,
    )


if __name__ == "__main__":
    main()
