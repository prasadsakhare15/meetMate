"""Durable SQLite queue for indexing and removing meeting passages."""

import time


class RagJobs:
    def __init__(self, repository):
        self.repository = repository

    @staticmethod
    def enqueue_in(connection, meeting_id, user_id, index_key):
        connection.execute("""
            INSERT OR IGNORE INTO rag_jobs
            (meeting_id, index_key, owner_user_id, operation, status, attempts, available_at)
            VALUES (?, ?, ?, 'index', 'pending', 0, 0)
        """, (meeting_id, index_key, user_id))

    def seed(self, index_key):
        connection = self.repository._connect()
        try:
            with connection:
                connection.execute("""
                    INSERT OR IGNORE INTO rag_jobs
                    (meeting_id, index_key, owner_user_id, operation, status, attempts, available_at)
                    SELECT meeting_id, ?, owner_user_id, 'index', 'pending', 0, 0
                    FROM meeting_history
                """, (index_key,))
        finally:
            connection.close()

    def claim(self, index_key, now=None):
        now = time.time() if now is None else now
        connection = self.repository._connect()
        try:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute("""
                    SELECT * FROM rag_jobs WHERE
                    ((operation = 'index' AND index_key = ?) OR operation = 'delete')
                    AND ((status IN ('pending', 'retry') AND available_at <= ?)
                         OR (status = 'running' AND available_at <= ?))
                    ORDER BY available_at, meeting_id LIMIT 1
                """, (index_key, now, now)).fetchone()
                if row is None:
                    return None
                connection.execute("""
                    UPDATE rag_jobs SET status = 'running', attempts = attempts + 1,
                    available_at = ? WHERE meeting_id = ? AND index_key = ?
                """, (now + 900, row["meeting_id"], row["index_key"]))
                job = dict(row)
                job["attempts"] += 1
                return job
        finally:
            connection.close()

    def finish(self, job, error=None, now=None):
        now = time.time() if now is None else now
        delay = min(300, 2 ** min(job["attempts"], 9)) if error else 0
        connection = self.repository._connect()
        try:
            with connection:
                if job["operation"] == "delete" and not error:
                    connection.execute("""
                        DELETE FROM rag_jobs WHERE meeting_id = ? AND index_key = ?
                        AND operation = 'delete' AND status = 'running'
                    """, (job["meeting_id"], job["index_key"]))
                    return
                connection.execute("""
                    UPDATE rag_jobs SET status = ?, available_at = ?, last_error = ?
                    WHERE meeting_id = ? AND index_key = ? AND operation = ? AND status = 'running'
                """, ("retry" if error else "done", now + delay,
                      str(error)[:300] if error else None, job["meeting_id"],
                      job["index_key"], job["operation"]))
        finally:
            connection.close()

    def ready(self, meeting_id, index_key, user_id):
        connection = self.repository._connect()
        try:
            return connection.execute("""
                SELECT 1 FROM rag_jobs WHERE meeting_id = ? AND index_key = ?
                AND owner_user_id = ? AND operation = 'index' AND status = 'done'
            """, (meeting_id, index_key, user_id)).fetchone() is not None
        finally:
            connection.close()

    def status(self, user_id, meeting_id, index_key):
        connection = self.repository._connect()
        try:
            row = connection.execute("""
                SELECT status, attempts FROM rag_jobs WHERE owner_user_id = ?
                AND meeting_id = ? AND index_key = ? AND operation = 'index'
            """, (user_id, meeting_id, index_key)).fetchone()
            return dict(row) if row else {"status": "not_queued", "attempts": 0}
        finally:
            connection.close()
