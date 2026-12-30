"""Saved meeting reports and review state for email drafts."""

import json
import time
from datetime import datetime, timezone
from uuid import uuid4


def initialize(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS workflow_runs (
            id TEXT PRIMARY KEY, owner_user_id TEXT NOT NULL, kind TEXT NOT NULL,
            meeting_ids_json TEXT NOT NULL, result_json TEXT NOT NULL,
            status TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL
        )
    """)
    connection.execute("""CREATE INDEX IF NOT EXISTS workflow_owner_date
        ON workflow_runs(owner_user_id, created_at DESC)""")


def unpack(row):
    if row is None:
        return None
    item = dict(row)
    item.pop("owner_user_id")
    item["meeting_ids"] = json.loads(item.pop("meeting_ids_json"))
    item["result"] = json.loads(item.pop("result_json"))
    return item


class WorkflowStore:
    def __init__(self, repository):
        self.repo = repository

    def save(self, user, kind, meeting_ids, result):
        run_id, now = str(uuid4()), time.time()
        connection = self.repo._connect()
        try:
            with connection:
                connection.execute("""INSERT INTO workflow_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (run_id, user, kind, json.dumps(meeting_ids), json.dumps(result, ensure_ascii=False),
                     "draft" if kind == "follow_up_email" else "generated", now, now))
            return self.get(user, run_id)
        finally:
            connection.close()

    def get(self, user, run_id):
        connection = self.repo._connect()
        try:
            return unpack(connection.execute("SELECT * FROM workflow_runs WHERE owner_user_id = ? AND id = ?",
                                             (user, run_id)).fetchone())
        finally:
            connection.close()

    def list(self, user, limit=30, offset=0):
        connection = self.repo._connect()
        try:
            rows = connection.execute("""SELECT * FROM workflow_runs WHERE owner_user_id = ?
                ORDER BY created_at DESC, id LIMIT ? OFFSET ?""", (user, limit, offset)).fetchall()
            return [unpack(row) for row in rows]
        finally:
            connection.close()

    def review(self, user, run_id, version, changes=None, approve=False):
        connection = self.repo._connect()
        try:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute("""SELECT * FROM workflow_runs
                    WHERE owner_user_id = ? AND id = ? AND kind = 'follow_up_email'""",
                    (user, run_id)).fetchone()
                if row is None:
                    return None
                if row["updated_at"] != version:
                    raise ValueError("Draft changed. Refresh before reviewing it.")
                result = json.loads(row["result_json"])
                if changes:
                    result.update(changes)
                status = "approved" if approve else "draft"
                connection.execute("""UPDATE workflow_runs SET result_json = ?, status = ?, updated_at = ?
                    WHERE owner_user_id = ? AND id = ?""",
                    (json.dumps(result, ensure_ascii=False), status, time.time(), user, run_id))
            return self.get(user, run_id)
        finally:
            connection.close()

    def dashboard(self, user):
        connection = self.repo._connect()
        try:
            counts = {row["status"]: row["n"] for row in connection.execute(
                "SELECT status, COUNT(*) AS n FROM action_items WHERE owner_user_id = ? GROUP BY status", (user,))}
            meetings = connection.execute("SELECT COUNT(*) FROM meeting_history WHERE owner_user_id = ?",
                                          (user,)).fetchone()[0]
            overdue = connection.execute("""SELECT COUNT(*) FROM action_items WHERE owner_user_id = ?
                AND status != 'Completed' AND due_date < ?""",
                (user, datetime.now(timezone.utc).date().isoformat())).fetchone()[0]
        finally:
            connection.close()
        return {"meeting_count": meetings, "task_counts": counts, "overdue_count": overdue,
                "recent_runs": self.list(user, 12)}
