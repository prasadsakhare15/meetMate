"""Persistent action items and resumable extraction jobs."""

import json
import time
from datetime import datetime, timezone
from uuid import uuid4


def initialize(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS action_items (
            id TEXT PRIMARY KEY, owner_user_id TEXT NOT NULL, meeting_id TEXT NOT NULL,
            description TEXT NOT NULL, assignee TEXT, deadline_text TEXT, due_date TEXT,
            status TEXT NOT NULL, source_start REAL, source_end REAL, source_text TEXT,
            created_at REAL NOT NULL, updated_at REAL NOT NULL
        )
    """)
    connection.execute("CREATE INDEX IF NOT EXISTS action_items_owner ON action_items(owner_user_id, meeting_id)")
    connection.execute("""
        CREATE TABLE IF NOT EXISTS action_jobs (
            meeting_id TEXT PRIMARY KEY, owner_user_id TEXT NOT NULL,
            status TEXT NOT NULL, attempts INTEGER NOT NULL, available_at REAL NOT NULL,
            lease_token TEXT, next_batch INTEGER NOT NULL, results_json TEXT NOT NULL,
            last_error TEXT
        )
    """)


def enqueue_in(connection, meeting_id, user_id):
    connection.execute("""
        INSERT OR IGNORE INTO action_jobs
        (meeting_id, owner_user_id, status, attempts, available_at, next_batch, results_json)
        VALUES (?, ?, 'pending', 0, 0, 0, '[]')
    """, (meeting_id, user_id))


class ActionStore:
    def __init__(self, repository):
        self.repo = repository

    def enqueue(self, user, meeting_id):
        connection = self.repo._connect()
        try:
            with connection:
                if not connection.execute("SELECT 1 FROM meeting_history WHERE owner_user_id = ? AND meeting_id = ?",
                                          (user, meeting_id)).fetchone():
                    return False
                enqueue_in(connection, meeting_id, user)
                connection.execute("""UPDATE action_jobs SET status = 'pending', attempts = 0,
                    available_at = 0, lease_token = NULL, last_error = NULL
                    WHERE meeting_id = ? AND owner_user_id = ? AND status = 'failed'""", (meeting_id, user))
                return True
        finally:
            connection.close()

    def claim(self, now=None):
        now = time.time() if now is None else now
        connection = self.repo._connect()
        try:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute("""SELECT * FROM action_jobs WHERE
                    status IN ('pending', 'retry', 'running') AND available_at <= ?
                    ORDER BY available_at, meeting_id LIMIT 1""", (now,)).fetchone()
                if row is None:
                    return None
                token = str(uuid4())
                connection.execute("""UPDATE action_jobs SET status = 'running', attempts = attempts + 1,
                    available_at = ?, lease_token = ? WHERE meeting_id = ?""", (now + 120, token, row["meeting_id"]))
                job = dict(row)
                job.update(lease_token=token, attempts=row["attempts"] + 1)
                job["results"] = json.loads(row["results_json"])
                return job
        finally:
            connection.close()

    def checkpoint(self, job, next_batch, results):
        connection = self.repo._connect()
        try:
            with connection:
                cursor = connection.execute("""UPDATE action_jobs SET next_batch = ?, results_json = ?,
                    available_at = ? WHERE meeting_id = ? AND lease_token = ? AND status = 'running'""",
                    (next_batch, json.dumps(results, ensure_ascii=False), time.time() + 120,
                     job["meeting_id"], job["lease_token"]))
                return cursor.rowcount > 0
        finally:
            connection.close()

    def finish(self, job, results):
        connection = self.repo._connect()
        try:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                valid = connection.execute("""SELECT 1 FROM action_jobs j JOIN meeting_history h
                    ON h.meeting_id = j.meeting_id AND h.owner_user_id = j.owner_user_id
                    WHERE j.meeting_id = ? AND j.lease_token = ? AND j.status = 'running'""",
                    (job["meeting_id"], job["lease_token"])).fetchone()
                if not valid:
                    return False
                now = time.time()
                for item in results:
                    connection.execute("""INSERT INTO action_items
                        (id, owner_user_id, meeting_id, description, assignee, deadline_text, due_date,
                         status, source_start, source_end, source_text, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, 'Pending', ?, ?, ?, ?, ?)""",
                        (str(uuid4()), job["owner_user_id"], job["meeting_id"], item["description"],
                         item["assignee"], item["deadline_text"], item["due_date"], item["source_start"],
                         item["source_end"], item["source_text"], now, now))
                connection.execute("""UPDATE action_jobs SET status = 'done', lease_token = NULL,
                    results_json = '[]', last_error = NULL WHERE meeting_id = ?""", (job["meeting_id"],))
                return True
        finally:
            connection.close()

    def fail(self, job, error):
        connection = self.repo._connect()
        try:
            with connection:
                status = "failed" if job["attempts"] >= 5 else "retry"
                connection.execute("""UPDATE action_jobs SET status = ?, available_at = ?,
                    lease_token = NULL, last_error = ? WHERE meeting_id = ? AND lease_token = ?""",
                    (status, time.time() + min(300, 2 ** job["attempts"]), str(error)[:100],
                     job["meeting_id"], job["lease_token"]))
        finally:
            connection.close()

    def release(self, job, discard=False):
        connection = self.repo._connect()
        try:
            with connection:
                if discard:
                    connection.execute("DELETE FROM action_jobs WHERE meeting_id = ? AND lease_token = ?",
                                       (job["meeting_id"], job["lease_token"]))
                else:
                    connection.execute("""UPDATE action_jobs SET status = 'pending', available_at = 0,
                        lease_token = NULL WHERE meeting_id = ? AND lease_token = ?""",
                        (job["meeting_id"], job["lease_token"]))
        finally:
            connection.close()

    def job_status(self, user, meeting_id):
        connection = self.repo._connect()
        try:
            row = connection.execute("SELECT status, attempts FROM action_jobs WHERE owner_user_id = ? AND meeting_id = ?",
                                     (user, meeting_id)).fetchone()
            return dict(row) if row else {"status": "not_queued", "attempts": 0}
        finally:
            connection.close()

    @staticmethod
    def _item(row):
        if row is None:
            return None
        item = dict(row)
        item.pop("owner_user_id", None)
        item["overdue"] = bool(item["due_date"] and item["status"] != "Completed" and
                               item["due_date"] < datetime.now(timezone.utc).date().isoformat())
        return item

    def list_items(self, user, meeting_id=None, status=None, limit=100, offset=0, overdue=False):
        connection = self.repo._connect()
        try:
            rows = connection.execute("""SELECT a.*, h.title AS meeting_title FROM action_items a
                LEFT JOIN meeting_history h ON h.meeting_id = a.meeting_id
                WHERE a.owner_user_id = ? AND (? IS NULL OR a.meeting_id = ?)
                AND (? IS NULL OR a.status = ?) AND (? = 0 OR
                    (a.status != 'Completed' AND a.due_date IS NOT NULL AND a.due_date < ?))
                ORDER BY a.created_at DESC, a.id LIMIT ? OFFSET ?""",
                (user, meeting_id, meeting_id, status, status, overdue,
                 datetime.now(timezone.utc).date().isoformat(), limit, offset)).fetchall()
            return [self._item(row) for row in rows]
        finally:
            connection.close()

    def update(self, user, item_id, changes):
        allowed = {"description", "assignee", "deadline_text", "due_date", "status"}
        changes = {key: value for key, value in changes.items() if key in allowed}
        connection = self.repo._connect()
        try:
            with connection:
                if changes:
                    changes["updated_at"] = time.time()
                    columns = ", ".join(f"{key} = ?" for key in changes)
                    connection.execute(f"UPDATE action_items SET {columns} WHERE owner_user_id = ? AND id = ?",
                                       (*changes.values(), user, item_id))
                row = connection.execute("SELECT * FROM action_items WHERE owner_user_id = ? AND id = ?",
                                         (user, item_id)).fetchone()
                return self._item(row)
        finally:
            connection.close()

    def delete(self, user, item_id):
        connection = self.repo._connect()
        try:
            with connection:
                return connection.execute("DELETE FROM action_items WHERE owner_user_id = ? AND id = ?",
                                          (user, item_id)).rowcount > 0
        finally:
            connection.close()
