"""Durable, owner-scoped history of completed meetings."""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import action_store
import workflow_store
from rag_config import RagConfig
from rag_jobs import RagJobs


def default_title(started_at):
    date = datetime.fromtimestamp(started_at, timezone.utc)
    return f"Meeting {date:%Y-%m-%d %H:%M} UTC"


class MeetingRepository:
    def __init__(self, database_path=None):
        self.database_path = Path(database_path or Path(__file__).with_name("users.db"))

    def _connect(self):
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("""
            CREATE TABLE IF NOT EXISTS meeting_history (
                meeting_id TEXT PRIMARY KEY,
                owner_user_id TEXT NOT NULL,
                title TEXT NOT NULL,
                started_at REAL NOT NULL,
                ended_at REAL NOT NULL,
                transcript_json TEXT NOT NULL,
                segment_count INTEGER NOT NULL
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS meeting_history_owner_date
            ON meeting_history(owner_user_id, started_at DESC)
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS meeting_setups (
                meeting_id TEXT PRIMARY KEY,
                owner_user_id TEXT NOT NULL,
                context_json TEXT NOT NULL
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS rag_jobs (
                meeting_id TEXT NOT NULL,
                index_key TEXT NOT NULL,
                owner_user_id TEXT NOT NULL,
                operation TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL,
                available_at REAL NOT NULL,
                last_error TEXT,
                PRIMARY KEY (meeting_id, index_key)
            )
        """)
        action_store.initialize(connection)
        workflow_store.initialize(connection)
        return connection

    def save_setup(self, user_id, meeting_id, context):
        connection = self._connect()
        try:
            with connection:
                cursor = connection.execute("""
                    INSERT INTO meeting_setups (meeting_id, owner_user_id, context_json)
                    VALUES (?, ?, ?)
                    ON CONFLICT(meeting_id) DO UPDATE SET context_json = excluded.context_json
                    WHERE meeting_setups.owner_user_id = excluded.owner_user_id
                """, (meeting_id, user_id, json.dumps(context, ensure_ascii=False)))
                if cursor.rowcount == 0:
                    raise ValueError("Meeting setup is unavailable.")
        finally:
            connection.close()

    def load_setup(self, user_id, meeting_id):
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT owner_user_id, context_json FROM meeting_setups WHERE meeting_id = ?",
                (meeting_id,),
            ).fetchone()
            if row is None:
                return None
            if row["owner_user_id"] != user_id:
                raise ValueError("Meeting setup is unavailable.")
            return json.loads(row["context_json"])
        finally:
            connection.close()

    def list_setups(self, user_id):
        connection = self._connect()
        try:
            rows = connection.execute("""
                SELECT s.meeting_id, s.context_json FROM meeting_setups s
                LEFT JOIN meeting_history h ON h.meeting_id = s.meeting_id
                WHERE s.owner_user_id = ? AND h.meeting_id IS NULL
                ORDER BY s.rowid DESC LIMIT 100
            """, (user_id,)).fetchall()
            return [{"meeting_id": row["meeting_id"],
                     "title": json.loads(row["context_json"]).get("title") or "Untitled setup"}
                    for row in rows]
        finally:
            connection.close()

    def completed_by_user(self, user_id, meeting_id):
        connection = self._connect()
        try:
            return connection.execute(
                "SELECT 1 FROM meeting_history WHERE owner_user_id = ? AND meeting_id = ?",
                (user_id, meeting_id),
            ).fetchone() is not None
        finally:
            connection.close()

    def save_completed(self, state):
        """Archive once. Replaying an end or recovering a snapshot is safe."""
        if not state.ended or not state.owner_user_id:
            return
        transcript = json.dumps(state.store.segments, ensure_ascii=False)
        connection = self._connect()
        try:
            with connection:
                inserted = connection.execute("""
                    INSERT INTO meeting_history
                    (meeting_id, owner_user_id, title, started_at, ended_at,
                     transcript_json, segment_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(meeting_id) DO NOTHING
                """, (state.meeting_id, state.owner_user_id,
                      ((state.setup or {}).get("title", "").strip() or default_title(state.started_at)), state.started_at,
                      state.ended_at, transcript, len(state.store.segments))).rowcount
                RagJobs.enqueue_in(connection, state.meeting_id, state.owner_user_id,
                                   RagConfig.from_env().index_key)
                if inserted:
                    action_store.enqueue_in(connection, state.meeting_id, state.owner_user_id)
        finally:
            connection.close()

    def list_for_user(self, user_id, limit=50, offset=0, query=""):
        connection = self._connect()
        try:
            rows = connection.execute("""
                SELECT meeting_id, title, started_at, ended_at, segment_count
                FROM meeting_history WHERE owner_user_id = ?
                AND (instr(lower(title), lower(?)) > 0 OR
                     instr(lower(transcript_json), lower(?)) > 0)
                ORDER BY started_at DESC, meeting_id LIMIT ? OFFSET ?
            """, (user_id, query, query, limit, offset)).fetchall()
            return [dict(row) for row in rows]
        finally:
            connection.close()

    def get_for_user(self, user_id, meeting_id):
        connection = self._connect()
        try:
            row = connection.execute("""
                SELECT meeting_id, title, started_at, ended_at, segment_count,
                       transcript_json FROM meeting_history
                WHERE owner_user_id = ? AND meeting_id = ?
            """, (user_id, meeting_id)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["segments"] = json.loads(result.pop("transcript_json"))
            return result
        finally:
            connection.close()

    def contains(self, meeting_id):
        connection = self._connect()
        try:
            return connection.execute(
                "SELECT 1 FROM meeting_history WHERE meeting_id = ?", (meeting_id,)
            ).fetchone() is not None
        finally:
            connection.close()

    def expire_before(self, cutoff):
        connection = self._connect()
        try:
            with connection:
                connection.execute("""UPDATE action_items SET source_text = NULL WHERE meeting_id IN
                    (SELECT meeting_id FROM meeting_history WHERE ended_at < ?)""", (cutoff,))
                connection.execute("""DELETE FROM action_jobs WHERE meeting_id IN
                    (SELECT meeting_id FROM meeting_history WHERE ended_at < ?)""", (cutoff,))
                connection.execute("""
                    UPDATE rag_jobs SET operation = 'delete', status = 'pending',
                    attempts = 0, available_at = 0, last_error = NULL
                    WHERE meeting_id IN (SELECT meeting_id FROM meeting_history WHERE ended_at < ?)
                """, (cutoff,))
                connection.execute("""
                    DELETE FROM meeting_setups WHERE meeting_id IN
                    (SELECT meeting_id FROM meeting_history WHERE ended_at < ?)
                """, (cutoff,))
                connection.execute("DELETE FROM meeting_history WHERE ended_at < ?", (cutoff,))
        finally:
            connection.close()
