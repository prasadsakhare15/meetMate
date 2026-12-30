"""Extract reviewable tasks from completed transcript batches."""

import json
import logging
import re
import threading
from datetime import datetime
from difflib import SequenceMatcher

from pydantic import BaseModel, Field

from action_store import ActionStore

logger = logging.getLogger(__name__)


class ExtractedItem(BaseModel):
    description: str = Field(min_length=1, max_length=1000)
    assignee: str | None = Field(default=None, max_length=160)
    deadline_text: str | None = Field(default=None, max_length=160)
    source_indices: list[int] = Field(min_length=1, max_length=10)


class ExtractionResult(BaseModel):
    items: list[ExtractedItem] = Field(max_length=30)


def transcript_batches(segments):
    units = []
    for index, segment in enumerate(segments):
        text = segment["text"].strip()
        for offset in range(0, len(text), 3000):
            units.append({"index": index, "speaker": segment["speaker"],
                          "start": segment["start"], "end": segment["end"],
                          "text": text[offset:offset + 3000]})
    batches, start = [], 0
    while start < len(units):
        end, size = start, 0
        while end < len(units) and (size + len(units[end]["text"]) <= 14000 or end == start):
            size += len(units[end]["text"])
            end += 1
        batches.append(units[start:end])
        if end == len(units):
            break
        start = max(start + 1, end - 2)
    return batches


def explicit_date(text):
    if not text:
        return None
    patterns = ((r"\b\d{4}-\d{2}-\d{2}\b", "%Y-%m-%d"),
                (r"\b[A-Za-z]+ \d{1,2}, \d{4}\b", "%B %d, %Y"),
                (r"\b[A-Za-z]+ \d{1,2}, \d{4}\b", "%b %d, %Y"),
                (r"\b\d{1,2} [A-Za-z]+ \d{4}\b", "%d %B %Y"),
                (r"\b\d{1,2} [A-Za-z]+ \d{4}\b", "%d %b %Y"))
    for pattern, fmt in patterns:
        match = re.search(pattern, text)
        if match:
            try:
                return datetime.strptime(match.group(), fmt).date().isoformat()
            except ValueError:
                continue
    return None


def validate_items(raw, batch):
    parsed = ExtractionResult.model_validate(raw)
    allowed = {}
    for unit in batch:
        allowed.setdefault(unit["index"], []).append(unit)
    result = []
    for item in parsed.items:
        if not item.description.strip() or any(index not in allowed for index in item.source_indices):
            continue
        units = [unit for index in sorted(set(item.source_indices)) for unit in allowed[index]]
        source = "\n".join(f"{unit['speaker']}: {unit['text']}" for unit in units)
        folded = " ".join(" ".join(unit["text"] for unit in units).casefold().split())
        assignee = (item.assignee or "").strip()
        deadline = (item.deadline_text or "").strip()
        if assignee and not re.search(r"(?<!\w)" + re.escape(assignee.casefold()) + r"(?!\w)", folded):
            assignee = ""
        if deadline and " ".join(deadline.casefold().split()) not in folded:
            deadline = ""
        result.append({"description": item.description.strip(), "assignee": assignee or None,
                       "deadline_text": deadline or None, "due_date": explicit_date(deadline),
                       "source_start": min(unit["start"] for unit in units),
                       "source_end": max(unit["end"] for unit in units), "source_text": source[:6000]})
    return result


def deduplicate(items):
    result = []
    for item in items:
        normalized = " ".join(item["description"].lower().split())
        duplicate = False
        for previous in result:
            other = " ".join(previous["description"].lower().split())
            overlap = item["source_start"] <= previous["source_end"] and previous["source_start"] <= item["source_end"]
            similarity = SequenceMatcher(None, normalized, other).ratio()
            if normalized == other or (overlap and similarity >= 0.78):
                duplicate = True
                break
        if not duplicate:
            result.append(item)
    return result


class ActionWorker:
    def __init__(self, repository, llm_factory):
        self.repo = repository
        self.store = ActionStore(repository)
        self.llm_factory = llm_factory
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="action-extractor", daemon=True)

    def process_one(self):
        job = self.store.claim()
        if job is None:
            return False
        try:
            meeting = self.repo.get_for_user(job["owner_user_id"], job["meeting_id"])
            if meeting is None:
                self.store.release(job, discard=True)
                return True
            batches = transcript_batches(meeting["segments"])
            results = job["results"]
            llm = None
            for index in range(job["next_batch"], len(batches)):
                if self.stop_event.is_set():
                    self.store.release(job)
                    return True
                if llm is None:
                    llm = self.llm_factory()
                raw = llm.extract_action_items(batches[index])
                results = deduplicate(results + validate_items(raw, batches[index]))
                if not self.store.checkpoint(job, index + 1, results):
                    return True
            self.store.finish(job, results)
        except Exception as error:
            logger.warning("Action extraction failed for meeting %s: %s", job["meeting_id"], type(error).__name__)
            self.store.fail(job, type(error).__name__)
        return True

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=5)

    def _run(self):
        while not self.stop_event.is_set():
            try:
                if self.process_one():
                    continue
            except Exception:
                logger.exception("Action worker failed")
            self.stop_event.wait(2)
