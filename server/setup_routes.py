"""Meeting setup drafts and supporting documents."""

import base64
import binascii
from io import BytesIO
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from pypdf import PdfReader

from meeting_registry import REGISTRY, is_meeting_id
from meeting_routes import current_user

router = APIRouter(prefix="/meeting-setups", tags=["meeting setup"])
MAX_DOCUMENT_BYTES = 3 * 1024 * 1024
MAX_DOCUMENT_TEXT = 12000


class DocumentInput(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    data_base64: str = Field(max_length=4 * ((MAX_DOCUMENT_BYTES + 2) // 3))


class SetupInput(BaseModel):
    title: str = Field(default="", max_length=160)
    objectives: str = Field(default="", max_length=3000)
    agenda: str = Field(default="", max_length=3000)
    project: str = Field(default="", max_length=3000)
    notes: str = Field(default="", max_length=3000)
    history_mode: Literal["none", "selected", "all_relevant"] = "none"
    meeting_ids: list[str] = Field(default_factory=list, max_length=50)
    documents: list[DocumentInput] = Field(default_factory=list, max_length=5)
    existing_documents: list[str] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def check_selection(self):
        if self.history_mode == "selected" and not self.meeting_ids:
            raise ValueError("Select at least one previous meeting.")
        if self.history_mode != "selected" and self.meeting_ids:
            raise ValueError("Meeting IDs are only used with selected history.")
        if len(set(self.meeting_ids)) != len(self.meeting_ids):
            raise ValueError("Duplicate meeting IDs are not allowed.")
        return self


def extract_document(document):
    name = document.name
    if Path(name).name != name or "\\" in name:
        raise ValueError("Document name must be a filename.")
    suffix = Path(name).suffix.lower()
    if suffix not in (".txt", ".pdf"):
        raise ValueError("Only PDF and TXT documents are supported.")
    try:
        data = base64.b64decode(document.data_base64, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError(f"Invalid file data for {name}.") from None
    if not data or len(data) > MAX_DOCUMENT_BYTES:
        raise ValueError(f"{name} must be between 1 byte and 3 MB.")
    try:
        if suffix == ".txt":
            text = data.decode("utf-8-sig")
        else:
            reader = PdfReader(BytesIO(data))
            if reader.is_encrypted or len(reader.pages) > 50:
                raise ValueError("Encrypted PDFs and PDFs over 50 pages are unsupported.")
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except ValueError:
        raise
    except Exception:
        raise ValueError(f"Could not read {name}.") from None
    text = text.strip()
    if not text:
        raise ValueError(f"No text found in {name}. Scanned PDFs need OCR first.")
    return {"name": name, "text": text[:MAX_DOCUMENT_TEXT],
            "truncated": len(text) > MAX_DOCUMENT_TEXT}


@router.put("/{meeting_id}")
def save_setup(meeting_id: str, body: SetupInput, user_id: Annotated[str, Depends(current_user)]):
    if not is_meeting_id(meeting_id):
        raise HTTPException(status_code=400, detail="Invalid meeting ID.")
    repo = REGISTRY.repository
    if REGISTRY.get(meeting_id) is not None or repo.contains(meeting_id):
        raise HTTPException(status_code=409, detail="This meeting has already started.")
    for previous_id in body.meeting_ids:
        if not is_meeting_id(previous_id) or not repo.completed_by_user(user_id, previous_id):
            raise HTTPException(status_code=404, detail="A selected meeting was not found.")
    try:
        previous = repo.load_setup(user_id, meeting_id) or {}
        previous_docs = {doc["name"]: doc for doc in previous.get("documents", [])}
        if any(name not in previous_docs for name in body.existing_documents):
            raise ValueError("A saved document was not found.")
        documents = [previous_docs[name] for name in body.existing_documents]
        documents.extend(extract_document(document) for document in body.documents)
        if len(documents) > 5:
            raise ValueError("Choose up to five documents.")
        if len({doc["name"] for doc in documents}) != len(documents):
            raise ValueError("Document filenames must be unique.")
        context = body.model_dump(exclude={"documents", "existing_documents"})
        context["documents"] = documents
        repo.save_setup(user_id, meeting_id, context)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    return {"meeting_id": meeting_id, "documents": [
        {"name": doc["name"], "truncated": doc["truncated"]} for doc in documents
    ]}


@router.get("")
def list_setups(user_id: Annotated[str, Depends(current_user)]):
    return {"setups": [item for item in REGISTRY.repository.list_setups(user_id)
                       if REGISTRY.get(item["meeting_id"]) is None]}


@router.get("/{meeting_id}")
def get_setup(meeting_id: str, user_id: Annotated[str, Depends(current_user)]):
    if not is_meeting_id(meeting_id) or REGISTRY.get(meeting_id) is not None or REGISTRY.repository.contains(meeting_id):
        raise HTTPException(status_code=404, detail="Setup not found.")
    try:
        context = REGISTRY.repository.load_setup(user_id, meeting_id)
    except ValueError:
        context = None
    if context is None:
        raise HTTPException(status_code=404, detail="Setup not found.")
    context["documents"] = [{"name": doc["name"], "truncated": doc["truncated"]}
                            for doc in context.get("documents", [])]
    return {"meeting_id": meeting_id, "context": context}


def format_setup_context(setup):
    if not setup:
        return ""
    lines = ["USER-PROVIDED MEETING CONTEXT:"]
    for key, label in (("title", "Title"), ("objectives", "Objectives"),
                       ("agenda", "Agenda"), ("project", "Project"), ("notes", "Notes")):
        if setup.get(key, "").strip():
            lines.append(f"{label}: {setup[key]}")
    documents = setup.get("documents", [])
    # Bound live prompt size while giving each uploaded document a share.
    per_document = min(MAX_DOCUMENT_TEXT, 16000 // max(1, len(documents)))
    for document in documents:
        lines.append(f"Document {document['name']}:\n{document['text'][:per_document]}")
    return "\n".join(lines) if len(lines) > 1 else ""
