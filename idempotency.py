"""Durable at-most-once processing for incoming Telegram updates."""
import asyncio
import functools
import logging
from datetime import datetime, timedelta, timezone

from database.connection import connect

log = logging.getLogger(__name__)


def _utc_now():
    return datetime.now(timezone.utc)


def ensure_schema():
    """Compatibility no-op: Alembic owns all schema changes."""
    return None


def claim_update(update_id):
    """Atomically claim an update. False means this ID was already claimed."""
    if isinstance(update_id, bool) or not isinstance(update_id, int) or update_id < 0:
        raise ValueError("update_id must be a non-negative integer")
    with connect() as connection:
        cursor = connection.execute(
            """INSERT INTO telegram_processed_updates (update_id, status, received_at)
               VALUES (?, 'processing', ?) ON CONFLICT (update_id) DO NOTHING""",
            (update_id, _utc_now()),
        )
        return cursor.rowcount == 1


def mark_update_completed(update_id):
    with connect() as connection:
        cursor = connection.execute(
            """UPDATE telegram_processed_updates
               SET status='completed', completed_at=?, error_type=NULL
               WHERE update_id=? AND status='processing'""",
            (_utc_now(), update_id),
        )
        return cursor.rowcount == 1


def mark_update_failed(update_id, error):
    with connect() as connection:
        cursor = connection.execute(
            """UPDATE telegram_processed_updates
               SET status='failed', completed_at=?, error_type=?
               WHERE update_id=? AND status='processing'""",
            (_utc_now(), type(error).__name__, update_id),
        )
        return cursor.rowcount == 1


def cleanup_processed_updates(retention_days=30):
    """Delete old terminal rows only. Processing rows are never auto-deleted."""
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 1:
        raise ValueError("retention_days must be a positive integer")
    cutoff = _utc_now() - timedelta(days=retention_days)
    with connect() as connection:
        cursor = connection.execute(
            """DELETE FROM telegram_processed_updates
               WHERE status IN ('completed', 'failed') AND completed_at < ?""",
            (cutoff,),
        )
        return cursor.rowcount


def idempotent_update(handler):
    """Ensure a Telegram update's handler body runs at most once per update_id."""
    @functools.wraps(handler)
    async def wrapped(update, context):
        update_id = getattr(update, "update_id", None)
        if isinstance(update_id, bool) or not isinstance(update_id, int) or update_id < 0:
            raise ValueError("Telegram update is missing a valid update_id")

        # Fail closed if PostgreSQL is unavailable or the ID was already claimed.
        if not await asyncio.to_thread(claim_update, update_id):
            log.info("Ignoring duplicate Telegram update_id=%s", update_id)
            return None

        try:
            result = await handler(update, context)
        except Exception as error:
            try:
                if not await asyncio.to_thread(mark_update_failed, update_id, error):
                    log.error("Could not mark failed update_id=%s as failed", update_id)
            except Exception:
                log.exception("Could not persist failed status for update_id=%s", update_id)
            raise
        else:
            try:
                if not await asyncio.to_thread(mark_update_completed, update_id):
                    log.critical("Could not mark update_id=%s completed; duplicate remains blocked", update_id)
            except Exception:
                # Do not replay a handler whose external side effects may have happened.
                log.exception("Could not persist completed status for update_id=%s; duplicate remains blocked",
                              update_id)
            return result

    return wrapped
