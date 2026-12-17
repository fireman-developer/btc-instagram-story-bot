"""SQLite persistence layer for scheduled posts and crash recovery."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

STATUS_PENDING = "PENDING"
STATUS_RUNNING = "RUNNING"
STATUS_COMPLETED = "COMPLETED"
STATUS_FAILED = "FAILED"
STATUS_SKIPPED = "SKIPPED"

VALID_STATUSES = {
    STATUS_PENDING,
    STATUS_RUNNING,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_SKIPPED,
}


class Database:
    """Thread-safe SQLite repository for tracking scheduled Instagram post slots."""

    def __init__(self, db_path: str | Path, timezone_name: str = "Asia/Tehran") -> None:
        self.db_path = Path(db_path)
        self.tz = ZoneInfo(timezone_name)
        self.init_db()

    def _now_iso(self) -> str:
        return datetime.now(self.tz).isoformat()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        """Create tables and indexes if they do not exist."""
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scheduled_posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    slot_date TEXT NOT NULL,
                    base_hour TEXT NOT NULL,
                    scheduled_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    btc_price TEXT,
                    media_id TEXT,
                    error_log TEXT,
                    updated_at TEXT NOT NULL,
                    UNIQUE(slot_date, base_hour)
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_scheduled_posts_date_status
                ON scheduled_posts (slot_date, status);
                """
            )
        logger.debug("SQLite database initialized at %s", self.db_path)

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def get_slot(self, slot_date: str, base_hour: str) -> dict[str, Any] | None:
        """Fetch a single slot by (slot_date, base_hour)."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM scheduled_posts
                WHERE slot_date = ? AND base_hour = ?
                """,
                (slot_date, base_hour),
            ).fetchone()
            return self._row_to_dict(row)

    def get_slot_by_id(self, slot_id: int) -> dict[str, Any] | None:
        """Fetch a single slot by primary key ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM scheduled_posts WHERE id = ?",
                (slot_id,),
            ).fetchone()
            return self._row_to_dict(row)

    def is_slot_completed(self, slot_date: str, base_hour: str) -> bool:
        """Return True if the slot already completed successfully."""
        slot = self.get_slot(slot_date, base_hour)
        return slot is not None and slot["status"] == STATUS_COMPLETED

    def create_slot_if_absent(
        self,
        slot_date: str,
        base_hour: str,
        scheduled_at: str,
    ) -> tuple[dict[str, Any], bool]:
        """Insert a PENDING slot if (slot_date, base_hour) does not exist yet.

        Returns (slot_dict, created_bool).
        """
        now_iso = self._now_iso()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO scheduled_posts (
                    slot_date, base_hour, scheduled_at, status, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (slot_date, base_hour, scheduled_at, STATUS_PENDING, now_iso),
            )
            created = cursor.rowcount == 1
            row = conn.execute(
                """
                SELECT * FROM scheduled_posts
                WHERE slot_date = ? AND base_hour = ?
                """,
                (slot_date, base_hour),
            ).fetchone()
            assert row is not None
            return dict(row), created

    def create_manual_run_slot(self, slot_date: str, base_hour: str, scheduled_at: str) -> dict[str, Any]:
        """Insert an ad-hoc slot for --run-now execution and return it."""
        now_iso = self._now_iso()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO scheduled_posts (
                    slot_date, base_hour, scheduled_at, status, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (slot_date, base_hour, scheduled_at, STATUS_PENDING, now_iso),
            )
            row = conn.execute(
                "SELECT * FROM scheduled_posts WHERE id = ?",
                (cursor.lastrowid,),
            ).fetchone()
            assert row is not None
            return dict(row)

    def get_pending_slots_for_date(self, slot_date: str) -> list[dict[str, Any]]:
        """Return all PENDING slots for the given YYYY-MM-DD date ordered by scheduled_at."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM scheduled_posts
                WHERE slot_date = ? AND status = ?
                ORDER BY scheduled_at ASC
                """,
                (slot_date, STATUS_PENDING),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_stale_running_slots(self) -> list[dict[str, Any]]:
        """Return any slots left in RUNNING state from an unexpected termination."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM scheduled_posts
                WHERE status = ?
                ORDER BY scheduled_at ASC
                """,
                (STATUS_RUNNING,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_recent_slots(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return recent scheduled/published Story slots ordered newest first."""
        safe_limit = max(1, min(500, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM scheduled_posts
                ORDER BY slot_date DESC, scheduled_at DESC, id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_pending_slots_for_date(self, slot_date: str) -> int:
        """Delete PENDING slots for slot_date so today's schedule can be re-planned."""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM scheduled_posts WHERE slot_date = ? AND status = ?",
                (slot_date, STATUS_PENDING),
            )
            return cursor.rowcount

    def claim_slot_for_run(self, slot_id: int) -> bool:
        """Atomically transition a PENDING slot to RUNNING.

        Returns True only if this caller claimed the slot.
        """
        now_iso = self._now_iso()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE scheduled_posts
                SET status = ?, updated_at = ?
                WHERE id = ? AND status = ?
                """,
                (STATUS_RUNNING, now_iso, slot_id, STATUS_PENDING),
            )
            return cursor.rowcount == 1

    def mark_completed(self, slot_id: int, btc_price: str, media_id: str) -> None:
        """Mark a slot as COMPLETED with the published price and Instagram media ID."""
        now_iso = self._now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE scheduled_posts
                SET status = ?, btc_price = ?, media_id = ?, error_log = NULL, updated_at = ?
                WHERE id = ?
                """,
                (STATUS_COMPLETED, btc_price, media_id, now_iso, slot_id),
            )

    def mark_failed(
        self,
        slot_id: int,
        error_log: str,
        btc_price: str | None = None,
    ) -> None:
        """Mark a slot as FAILED and store error details."""
        now_iso = self._now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE scheduled_posts
                SET status = ?, btc_price = COALESCE(?, btc_price), error_log = ?, updated_at = ?
                WHERE id = ?
                """,
                (STATUS_FAILED, btc_price, error_log, now_iso, slot_id),
            )

    def mark_skipped(self, slot_id: int, reason: str) -> None:
        """Mark a missed PENDING slot as SKIPPED."""
        now_iso = self._now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE scheduled_posts
                SET status = ?, error_log = ?, updated_at = ?
                WHERE id = ? AND status = ?
                """,
                (STATUS_SKIPPED, reason, now_iso, slot_id, STATUS_PENDING),
            )
