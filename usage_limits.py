"""Per-user, persistent rate limits for LLM requests.

Limits are enforced in the same SQLite database as appointments. A single
BEGIN IMMEDIATE transaction makes check-and-record atomic across threads and
processes sharing this database file.
"""
import os
import sqlite3
import time
from pathlib import Path


DB = Path(__file__).with_name("clinic.sqlite3")
WINDOW_SECONDS = 60
DAY_SECONDS = 24 * 60 * 60


class InputTooLong(ValueError):
    pass


class UsageLimitExceeded(Exception):
    def __init__(self, retry_after, limit_type):
        self.retry_after = max(1, int(retry_after))
        self.limit_type = limit_type
        super().__init__(f"Per-user LLM {limit_type} limit exceeded")


def _positive_env_int(name, default):
    raw = os.getenv(name, str(default)).strip()
    try:
        value = int(raw)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} must be a positive integer") from error
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def get_user_limits():
    return (
        _positive_env_int("LLM_USER_REQUESTS_PER_MINUTE", 5),
        _positive_env_int("LLM_USER_REQUESTS_PER_24H", 50),
    )


def get_max_input_chars():
    return _positive_env_int("LLM_MAX_INPUT_CHARS", 2000)


def validate_input_length(message):
    maximum = get_max_input_chars()
    if not isinstance(message, str):
        raise ValueError("Message must be text")
    if len(message) > maximum:
        raise InputTooLong(f"Message exceeds the {maximum}-character limit")
    return len(message)


def _connect():
    connection = sqlite3.connect(DB, timeout=15)
    connection.execute("PRAGMA busy_timeout = 15000")
    return connection


def ensure_schema():
    connection = _connect()
    try:
        with connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS llm_usage_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
            """)
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_llm_usage_user_time "
                "ON llm_usage_events(user_id, created_at)"
            )
    finally:
        connection.close()


def check_and_record_request(user_id, per_minute_limit=None, per_24h_limit=None, now=None):
    """Record one accepted request or return (False, retry_seconds, limit_type).

    A request rejected by either quota is not inserted. The 24-hour quota is
    a rolling window. The caller should fail closed if this function raises.
    """
    if isinstance(user_id, bool) or user_id is None or not str(user_id).strip():
        raise ValueError("user_id is required")
    if per_minute_limit is None or per_24h_limit is None:
        configured_minute, configured_day = get_user_limits()
        per_minute_limit = configured_minute if per_minute_limit is None else per_minute_limit
        per_24h_limit = configured_day if per_24h_limit is None else per_24h_limit
    for name, value in (("per_minute_limit", per_minute_limit), ("per_24h_limit", per_24h_limit)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{name} must be a positive integer")

    timestamp = time.time() if now is None else float(now)
    minute_cutoff = timestamp - WINDOW_SECONDS
    day_cutoff = timestamp - DAY_SECONDS
    ensure_schema()
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        # Old records are no longer needed for either configured window.
        # Global expiry prevents old events for inactive users accumulating forever.
        connection.execute(
            "DELETE FROM llm_usage_events WHERE created_at<=?",
            (day_cutoff,),
        )
        minute_count = connection.execute(
            "SELECT COUNT(*) FROM llm_usage_events WHERE user_id=? AND created_at>?",
            (str(user_id), minute_cutoff),
        ).fetchone()[0]
        if minute_count >= per_minute_limit:
            oldest = connection.execute(
                "SELECT MIN(created_at) FROM ("
                "SELECT created_at FROM llm_usage_events WHERE user_id=? AND created_at>? "
                "ORDER BY created_at LIMIT ?)",
                (str(user_id), minute_cutoff, per_minute_limit),
            ).fetchone()[0]
            connection.rollback()
            return False, max(1, int(oldest + WINDOW_SECONDS - timestamp + 0.999)), "minute"

        day_count = connection.execute(
            "SELECT COUNT(*) FROM llm_usage_events WHERE user_id=? AND created_at>?",
            (str(user_id), day_cutoff),
        ).fetchone()[0]
        if day_count >= per_24h_limit:
            oldest = connection.execute(
                "SELECT MIN(created_at) FROM ("
                "SELECT created_at FROM llm_usage_events WHERE user_id=? AND created_at>? "
                "ORDER BY created_at LIMIT ?)",
                (str(user_id), day_cutoff, per_24h_limit),
            ).fetchone()[0]
            connection.rollback()
            return False, max(1, int(oldest + DAY_SECONDS - timestamp + 0.999)), "24-hour"

        connection.execute(
            "INSERT INTO llm_usage_events(user_id, created_at) VALUES (?, ?)",
            (str(user_id), timestamp),
        )
        connection.commit()
        return True, 0, None
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def record_llm_request(user_id):
    per_minute, per_24h = get_user_limits()
    allowed, retry_after, limit_type = check_and_record_request(
        user_id, per_minute, per_24h
    )
    if not allowed:
        raise UsageLimitExceeded(retry_after, limit_type)
