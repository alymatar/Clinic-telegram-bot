"""Durable idempotency for incoming Telegram updates.

The policy is deliberately at-most-once: once an update_id is claimed, it is
never automatically reclaimed. A crash may leave a row in 'processing'; this
is safer than replaying an operation whose database/external side effect may
already have succeeded. Investigate such rows before any manual recovery.
"""
import functools
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

DB = Path(__file__).with_name("clinic.sqlite3")
log = logging.getLogger(__name__)


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _connect():
    connection = sqlite3.connect(DB, timeout=15)
    connection.execute("PRAGMA busy_timeout = 15000")
    return connection


def ensure_schema():
    """Create the update ledger if it does not exist."""
    connection = _connect()
    try:
        with connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS telegram_processed_updates (
                update_id INTEGER PRIMARY KEY,
                status TEXT NOT NULL CHECK(status IN ('processing', 'completed', 'failed')),
                received_at TEXT NOT NULL,
                completed_at TEXT,
                error_type TEXT
            )""")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_telegram_updates_status_completed "
                "ON telegram_processed_updates(status, completed_at)"
            )
    finally:
        connection.close()


def claim_update(update_id):
    """Atomically claim an update. Return False for every previously seen ID."""
    if isinstance(update_id, bool) or not isinstance(update_id, int) or update_id < 0:
        raise ValueError("update_id must be a non-negative integer")
    ensure_schema()
    connection = _connect()
    try:
        with connection:
            cursor = connection.execute(
                """INSERT OR IGNORE INTO telegram_processed_updates
                   (update_id, status, received_at)
                   VALUES (?, 'processing', ?)""",
                (update_id, _utc_now()),
            )
            return cursor.rowcount == 1
    finally:
        connection.close()


def mark_update_completed(update_id):
    """Mark a claimed update complete; never change a terminal state."""
    connection = _connect()
    try:
        with connection:
            cursor = connection.execute(
                """UPDATE telegram_processed_updates
                   SET status='completed', completed_at=?, error_type=NULL
                   WHERE update_id=? AND status='processing'""",
                (_utc_now(), update_id),
            )
            return cursor.rowcount == 1
    finally:
        connection.close()


def mark_update_failed(update_id, error):
    """Record a handler failure as terminal; retries use a new Telegram update."""
    connection = _connect()
    try:
        with connection:
            cursor = connection.execute(
                """UPDATE telegram_processed_updates
                   SET status='failed', completed_at=?, error_type=?
                   WHERE update_id=? AND status='processing'""",
                (_utc_now(), type(error).__name__, update_id),
            )
            return cursor.rowcount == 1
    finally:
        connection.close()


def cleanup_processed_updates(retention_days=30):
    """Delete old terminal rows only. 'processing' rows are never auto-deleted."""
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 1:
        raise ValueError("retention_days must be a positive integer")
    ensure_schema()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat(timespec="seconds")
    connection = _connect()
    try:
        with connection:
            cursor = connection.execute(
                """DELETE FROM telegram_processed_updates
                   WHERE status IN ('completed', 'failed') AND completed_at < ?""",
                (cutoff,),
            )
            return cursor.rowcount
    finally:
        connection.close()


def idempotent_update(handler):
    """Wrap a Telegram handler so one update_id can execute its body only once."""
    @functools.wraps(handler)
    async def wrapped(update, context):
        update_id = getattr(update, "update_id", None)
        if isinstance(update_id, bool) or not isinstance(update_id, int) or update_id < 0:
            raise ValueError("Telegram update is missing a valid update_id")

        # Fail closed: if SQLite cannot claim the update, do not run side effects.
        if not claim_update(update_id):
            log.info("Ignoring duplicate Telegram update_id=%s", update_id)
            return None

        try:
            result = await handler(update, context)
        except Exception as error:
            try:
                if not mark_update_failed(update_id, error):
                    log.error("Could not mark failed update_id=%s as failed", update_id)
            except Exception:
                # Keep the original handler exception. The row remains processing,
                # which still blocks duplicate execution.
                log.exception("Could not persist failed status for update_id=%s", update_id)
            raise
        else:
            try:
                if not mark_update_completed(update_id):
                    log.critical("Could not mark update_id=%s completed; duplicate remains blocked", update_id)
            except Exception:
                # Do not replay a handler whose side effects may already have happened.
                log.exception("Could not persist completed status for update_id=%s; duplicate remains blocked",
                              update_id)
            return result

    return wrapped
