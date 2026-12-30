"""Durable per-meeting state that outlives a single WebSocket connection.

A meeting is identified by the ``meeting_id`` the agent generates when the
user clicks "Start meeting". Everything below — rolling context, summary
bullets, transcript files, auto-suggest cooldown — is keyed by that id, so it
survives both a dropped WebSocket and a cloud server restart.
"""

import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from uuid import UUID

from meeting_context import MeetingContext
from meeting_repository import MeetingRepository
from transcript_store import TranscriptStore

logger = logging.getLogger(__name__)


# How long a disconnected or finished meeting stays resumable.
MEETING_TTL = int(os.getenv("MEETING_TTL_SECONDS", 6 * 60 * 60))
TRANSCRIPT_RETENTION_SECONDS = int(os.getenv("TRANSCRIPT_RETENTION_SECONDS", "0"))


def is_meeting_id(value):
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


class MeetingState:

    def __init__(
        self,
        meeting_id,
        transcript_dir="transcripts",
        state_dir="meetings",
        owner_user_id=None,
    ):

        self.meeting_id = meeting_id
        self.transcript_dir = transcript_dir
        self.state_dir = state_dir

        self.context = MeetingContext(recent_seconds=300)
        self.store = TranscriptStore(
            output_dir=transcript_dir,
            label=meeting_id,
        )
        self.owner_user_id = owner_user_id
        self.started_at = time.time()
        self.ended_at = None
        self.setup = None
        self.last_auto_suggest = 0.0
        self.last_auto_question = ""

        self.websocket = None
        self.generation = 0
        self.ended = False
        self.last_seen = time.time()

    # =================================================
    # CONNECTION BINDING
    # =================================================

    def attach(self, websocket):
        """Bind a socket, superseding any earlier session for this meeting."""

        self.generation += 1
        self.websocket = websocket
        self.touch()

        return self.generation

    def is_current(self, generation):
        return self.generation == generation

    def touch(self):
        self.last_seen = time.time()

    # =================================================
    # PERSISTENCE
    # =================================================

    @property
    def state_path(self):
        return os.path.join(
            self.state_dir,
            f"{self.meeting_id}.json",
        )

    def save(self):
        """Write the meeting to disk so a restart can pick it up again."""

        data = {
            "meeting_id": self.meeting_id,
            "owner_user_id": self.owner_user_id,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "setup": self.setup,
            "ended": self.ended,
            "last_seen": self.last_seen,
            "last_auto_suggest": self.last_auto_suggest,
            "last_auto_question": self.last_auto_question,
            "transcript": {
                "txt_file": self.store.txt_file,
                "json_file": self.store.json_file,
                "segment_count": len(self.store.segments),
            },
            "context": self.context.snapshot(),
        }

        os.makedirs(self.state_dir, exist_ok=True)

        # Write then swap, so a crash mid-write cannot corrupt the state.
        temporary = self.state_path + ".tmp"

        with open(temporary, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2, ensure_ascii=False)

        for attempt in range(4):
            try:
                os.replace(temporary, self.state_path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 3:
                    raise
                # A Windows reader can briefly block replacement of the snapshot.
                time.sleep(0.025 * (attempt + 1))

    @classmethod
    def load(cls, meeting_id, state_dir, transcript_dir):
        """Rebuild a meeting from its state file."""

        with open(
            os.path.join(state_dir, f"{meeting_id}.json"),
            encoding="utf-8",
        ) as file:
            data = json.load(file)

        state = cls(
            meeting_id,
            transcript_dir=transcript_dir,
            state_dir=state_dir,
            owner_user_id=data.get("owner_user_id"),
        )

        transcript = data.get("transcript", {})
        txt_file = transcript.get("txt_file")
        json_file = transcript.get("json_file")
        state.context.restore(data.get("context", {}))

        if txt_file and json_file:
            state.store = TranscriptStore.resume(
                txt_file, json_file, state.context, transcript.get("segment_count"),
            )

        state.ended = bool(data.get("ended", False))
        state.last_seen = float(
            data.get("last_seen", time.time())
        )
        # Older snapshots recorded the local start time in the export name.
        try:
            legacy_start = datetime.strptime(
                Path(state.store.json_file).name[:23], "meeting_%Y%m%d_%H%M%S"
            ).timestamp()
        except ValueError:
            legacy_start = state.last_seen - max(
                (segment["end"] for segment in state.store.segments), default=0
            )
        state.started_at = float(data.get("started_at", legacy_start))
        state.ended_at = float(data.get("ended_at") or state.last_seen) if state.ended else None
        state.setup = data.get("setup")
        state.last_auto_suggest = float(
            data.get("last_auto_suggest", 0.0)
        )
        state.last_auto_question = str(
            data.get("last_auto_question", "")
        )

        return state


class MeetingRegistry:

    def __init__(
        self,
        state_dir="meetings",
        transcript_dir="transcripts",
        ttl=None,
        transcript_retention=None,
        repository=None,
    ):

        self.state_dir = state_dir
        self.transcript_dir = transcript_dir
        self.ttl = MEETING_TTL if ttl is None else ttl
        self.transcript_retention = (
            TRANSCRIPT_RETENTION_SECONDS if transcript_retention is None else transcript_retention
        )
        self._last_transcript_prune = None
        self.repository = repository
        self._pending_archives = {}

        self._meetings = {}
        self._load_existing()
        self._prune_transcripts()

    def get(self, meeting_id):
        return self._meetings.get(meeting_id)

    def get_or_create(self, meeting_id, owner_user_id):
        """Return ``(state, created)``.

        ``created`` is False when an earlier meeting is resumed, whether it
        was still in memory or restored from disk after a restart.
        """

        if not is_meeting_id(meeting_id):
            raise ValueError("Invalid meeting ID.")

        self._evict()

        existing = self._meetings.get(meeting_id)

        if existing is not None:
            return existing, False

        state = self._load(meeting_id)

        if state is not None:
            self._meetings[meeting_id] = state
            return state, False

        if Path(self.state_dir, f"{meeting_id}.json").exists():
            raise ValueError("The saved meeting could not be restored.")

        if self.repository is not None and self.repository.contains(meeting_id):
            raise ValueError("This meeting has already ended.")

        state = MeetingState(
            meeting_id,
            transcript_dir=self.transcript_dir,
            state_dir=self.state_dir,
            owner_user_id=owner_user_id,
        )
        state.save()

        self._meetings[meeting_id] = state

        return state, True

    def end(self, meeting_id, owner_user_id):

        state = self._meetings.get(meeting_id)

        if state is None or state.owner_user_id != owner_user_id:
            return None

        state.ended = True
        state.touch()
        state.ended_at = state.last_seen
        state.save()
        state.store.flush_exports(force=True)
        self._archive(state)

        return state

    def _load(self, meeting_id):

        path = os.path.join(
            self.state_dir,
            f"{meeting_id}.json",
        )

        if not os.path.exists(path):
            return None

        try:
            state = MeetingState.load(
                meeting_id,
                self.state_dir,
                self.transcript_dir,
            )

        except Exception as e:
            print(f"Could not restore meeting {meeting_id}: {e}")
            return None

        if state.ended and not self._archive(state):
            return state

        if time.time() - state.last_seen > self.ttl:
            self._delete_state_file(meeting_id)
            return None

        print(f"Restored meeting {meeting_id} from disk.")

        return state

    def _load_existing(self):

        if not os.path.isdir(self.state_dir):
            return

        for name in os.listdir(self.state_dir):

            if not name.endswith(".json"):
                continue

            meeting_id = name[: -len(".json")]
            if not is_meeting_id(meeting_id):
                continue

            state = self._load(meeting_id)

            if state is not None:
                self._meetings[meeting_id] = state

    def _evict(self):

        cutoff = time.time() - self.ttl

        for meeting_id, state in list(self._meetings.items()):

            if state.websocket is not None or state.last_seen >= cutoff:
                continue

            print(f"Evicting stale meeting {meeting_id}.")

            if state.ended and not self._archive(state):
                continue

            self._meetings.pop(meeting_id, None)
            self._delete_state_file(meeting_id)

        self._prune_transcripts()

    def _prune_transcripts(self):
        """Expire closed transcripts only when an operator configures retention."""
        if self.transcript_retention <= 0:
            return
        now = time.time()
        if self._last_transcript_prune is not None and now - self._last_transcript_prune < 3600:
            return
        self._last_transcript_prune = now
        if self.repository is not None:
            try:
                self.repository.expire_before(now - self.transcript_retention)
            except sqlite3.Error:
                logger.exception("Could not expire meeting history")
        directory = Path(self.transcript_dir)
        if not directory.is_dir():
            return

        groups = {}
        for path in directory.iterdir():
            if path.suffix not in (".json", ".jsonl", ".txt") or path.is_symlink():
                continue
            prefix, _, meeting_id = path.stem.rpartition("_")
            if not re.fullmatch(r"meeting_\d{8}_\d{6}", prefix) or not is_meeting_id(meeting_id):
                continue
            state = self._meetings.get(meeting_id)
            if state is None and Path(self.state_dir, f"{meeting_id}.json").exists():
                continue
            if path.is_file() and (state is None or state.ended):
                groups.setdefault(path.stem, []).append(path)

        cutoff = now - self.transcript_retention
        for files in groups.values():
            try:
                if max(path.stat().st_mtime for path in files) < cutoff:
                    for path in files:
                        path.unlink(missing_ok=True)
            except OSError as error:
                print(f"Could not prune expired transcript: {error}")

    def _archive(self, state):
        if self.repository is None or not state.ended:
            return True
        # Do not re-import content that has already passed the retention limit.
        if self.transcript_retention > 0 and state.ended_at < time.time() - self.transcript_retention:
            self._pending_archives.pop(state.meeting_id, None)
            return True
        try:
            self.repository.save_completed(state)
            self._pending_archives.pop(state.meeting_id, None)
            return True
        except (sqlite3.Error, OSError):
            self._pending_archives[state.meeting_id] = state
            logger.exception("Could not archive meeting %s; snapshot retained", state.meeting_id)
            return False

    def retry_archives(self):
        for state in list(self._pending_archives.values()):
            self._archive(state)

    def _delete_state_file(self, meeting_id):

        try:
            os.remove(
                os.path.join(
                    self.state_dir,
                    f"{meeting_id}.json",
                )
            )
        except OSError:
            pass


REGISTRY = MeetingRegistry(repository=MeetingRepository())
