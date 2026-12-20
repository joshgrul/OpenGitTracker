"""SQLite state for accepted webhooks and per-channel delivery attempts."""

import json
import os
import sqlite3
import threading
import time
from pathlib import Path


_RETENTION_SECONDS = 7 * 24 * 60 * 60
_MAX_PENDING = 1000


class DeliveryConflict(Exception):
    """GitHub reused a delivery identifier with a different body."""


class QueueFull(Exception):
    """The notification queue has reached its pending delivery limit."""


class DeliveryState:
    def __init__(self, path):
        path = Path(path).expanduser()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError("TRACKER_STATE_FILE must point to a regular file")
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)

        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        try:
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.execute("PRAGMA secure_delete = ON")
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS deliveries (
                    id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    message TEXT,
                    finished_at REAL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    delivery_id TEXT REFERENCES deliveries(id) ON DELETE CASCADE,
                    channel TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    run_at REAL NOT NULL,
                    PRIMARY KEY (delivery_id, channel)
                );
                CREATE INDEX IF NOT EXISTS jobs_due ON jobs(status, run_at);
                CREATE INDEX IF NOT EXISTS deliveries_finished ON deliveries(finished_at);
                """
            )
        except sqlite3.Error:
            self._db.close()
            raise

    def enqueue(self, delivery_id, fingerprint, message, channels):
        now = time.time()
        with self._lock, self._db:
            existing = self._db.execute(
                "SELECT fingerprint FROM deliveries WHERE id = ?", (delivery_id,)
            ).fetchone()
            if existing:
                if existing[0] != fingerprint:
                    raise DeliveryConflict
                resumed = self._db.execute(
                    """
                    UPDATE jobs SET status = 'pending', attempts = 0, run_at = ?
                    WHERE delivery_id = ? AND status = 'failed'
                    """,
                    (now, delivery_id),
                )
                if resumed.rowcount:
                    self._db.execute(
                        "UPDATE deliveries SET finished_at = NULL WHERE id = ?", (delivery_id,)
                    )
                    return True
                return False

            self._db.execute(
                "DELETE FROM deliveries WHERE finished_at < ?", (now - _RETENTION_SECONDS,)
            )
            pending_count, = self._db.execute(
                "SELECT count(*) FROM deliveries WHERE finished_at IS NULL"
            ).fetchone()
            if pending_count >= _MAX_PENDING:
                raise QueueFull

            self._db.execute(
                "INSERT INTO deliveries (id, fingerprint, message) VALUES (?, ?, ?)",
                (delivery_id, fingerprint, json.dumps(message)),
            )
            self._db.executemany(
                "INSERT INTO jobs (delivery_id, channel, run_at) VALUES (?, ?, ?)",
                [(delivery_id, channel, now) for channel in channels],
            )
            return True

    def next_job(self):
        with self._lock:
            return self._db.execute(
                """
                SELECT jobs.delivery_id, jobs.channel, jobs.attempts, deliveries.message
                FROM jobs JOIN deliveries ON deliveries.id = jobs.delivery_id
                WHERE jobs.status = 'pending' AND jobs.run_at <= ?
                ORDER BY jobs.run_at LIMIT 1
                """,
                (time.time(),),
            ).fetchone()

    def finish_attempt(self, delivery_id, channel, attempts, status, delay):
        now = time.time()
        with self._lock, self._db:
            self._db.execute(
                """
                UPDATE jobs SET status = ?, attempts = ?, run_at = ?
                WHERE delivery_id = ? AND channel = ?
                """,
                (status, attempts, now + delay, delivery_id, channel),
            )
            self._db.execute(
                """
                UPDATE deliveries SET finished_at = ?, message = CASE
                    WHEN EXISTS (
                        SELECT 1 FROM jobs WHERE delivery_id = ? AND status = 'failed'
                    ) THEN message ELSE NULL END
                WHERE id = ? AND NOT EXISTS (
                    SELECT 1 FROM jobs WHERE delivery_id = ? AND status = 'pending'
                )
                """,
                (now, delivery_id, delivery_id, delivery_id),
            )

    def close(self):
        with self._lock:
            self._db.close()
