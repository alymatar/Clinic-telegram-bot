"""Per-user rolling LLM quotas enforced transactionally in PostgreSQL."""
from datetime import datetime, timedelta, timezone
import os
import time

from database.connection import connect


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


def ensure_schema():
    """Compatibility no-op: Alembic owns all schema changes."""
    return None


def check_and_record_request(user_id, per_minute_limit=None, per_24h_limit=None, now=None):
    """Atomically check both rolling quotas and record only accepted requests."""
    if isinstance(user_id, bool) or user_id is None or not str(user_id).strip():
        raise ValueError("user_id is required")
    user_key = str(user_id).strip()
    if per_minute_limit is None or per_24h_limit is None:
        configured_minute, configured_day = get_user_limits()
        per_minute_limit = configured_minute if per_minute_limit is None else per_minute_limit
        per_24h_limit = configured_day if per_24h_limit is None else per_24h_limit
    for name, value in (("per_minute_limit", per_minute_limit), ("per_24h_limit", per_24h_limit)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{name} must be a positive integer")

    timestamp = time.time() if now is None else float(now)
    current = datetime.fromtimestamp(timestamp, timezone.utc)
    minute_cutoff = current - timedelta(seconds=WINDOW_SECONDS)
    day_cutoff = current - timedelta(seconds=DAY_SECONDS)

    with connect() as connection:
        # Serialize only requests from the same user; unrelated users proceed concurrently.
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (user_key,))
        connection.execute("DELETE FROM llm_usage_events WHERE user_id=? AND created_at <= ?", (user_key, day_cutoff))

        minute_rows = connection.execute(
            """SELECT created_at FROM llm_usage_events
               WHERE user_id=? AND created_at>? ORDER BY created_at LIMIT ?""",
            (user_key, minute_cutoff, per_minute_limit),
        ).fetchall()
        if len(minute_rows) >= per_minute_limit:
            retry = (minute_rows[0][0] + timedelta(seconds=WINDOW_SECONDS) - current).total_seconds()
            return False, max(1, int(retry + 0.999)), "minute"

        day_rows = connection.execute(
            """SELECT created_at FROM llm_usage_events
               WHERE user_id=? AND created_at>? ORDER BY created_at LIMIT ?""",
            (user_key, day_cutoff, per_24h_limit),
        ).fetchall()
        if len(day_rows) >= per_24h_limit:
            retry = (day_rows[0][0] + timedelta(seconds=DAY_SECONDS) - current).total_seconds()
            return False, max(1, int(retry + 0.999)), "24-hour"

        connection.execute(
            "INSERT INTO llm_usage_events(user_id, created_at) VALUES (?, ?)",
            (user_key, current),
        )
    return True, 0, None


def record_llm_request(user_id):
    per_minute, per_24h = get_user_limits()
    allowed, retry_after, limit_type = check_and_record_request(
        user_id, per_minute, per_24h
    )
    if not allowed:
        raise UsageLimitExceeded(retry_after, limit_type)
