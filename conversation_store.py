"""PostgreSQL-backed conversation history and display-name storage."""
from datetime import datetime, timezone
import os

from database.connection import connect


def _env_int(name, default):
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def memory_tokens():
    return _env_int("MEMORY_TOKENS", 2500)


KEEP_MESSAGES_IN_DB = 300


def est_tokens(text):
    """Rough estimate (Arabic needs more tokens per character, so be generous)."""
    return len(str(text)) // 3 + 4


def get_memory(user_id):
    """Return (summary, recent, older) for this Telegram user only."""
    user_id = int(user_id)
    with connect() as connection:
        rows = connection.execute(
            "SELECT id, role, content FROM messages WHERE user_id=? ORDER BY id",
            (user_id,),
        ).fetchall()
        summary_row = connection.execute(
            "SELECT summary, upto_id FROM summaries WHERE user_id=?",
            (user_id,),
        ).fetchone()

    summary, upto_id = (summary_row[0], summary_row[1]) if summary_row else ("", 0)
    budget = memory_tokens()
    recent, used = [], 0
    for row in reversed(rows):
        cost = est_tokens(row[2])
        if recent and used + cost > budget:
            break
        recent.append(row)
        used += cost
    recent.reverse()
    first_recent_id = recent[0][0] if recent else 10**18
    older = [row for row in rows if upto_id < row[0] < first_recent_id]

    def as_messages(records):
        return [{"id": row[0], "role": row[1], "content": row[2]} for row in records]

    return summary, as_messages(recent), as_messages(older)


def get_history(user_id):
    _, recent, _ = get_memory(user_id)
    return [{"role": item["role"], "content": item["content"]} for item in recent]


def save_summary(user_id, summary, upto_id):
    with connect() as connection:
        connection.execute(
            """INSERT INTO summaries (user_id, summary, upto_id) VALUES (?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE
               SET summary=excluded.summary, upto_id=excluded.upto_id""",
            (int(user_id), summary.strip(), int(upto_id)),
        )
        connection.execute(
            """DELETE FROM messages
               WHERE user_id=? AND id<=? AND id NOT IN (
                   SELECT id FROM messages WHERE user_id=? ORDER BY id DESC LIMIT ?
               )""",
            (int(user_id), int(upto_id), int(user_id), KEEP_MESSAGES_IN_DB),
        )


def add_exchange(user_id, user_message, assistant_message):
    timestamp = datetime.now(timezone.utc)
    with connect() as connection:
        connection.execute(
            "INSERT INTO messages (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (int(user_id), "user", user_message, timestamp),
        )
        connection.execute(
            "INSERT INTO messages (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (int(user_id), "assistant", assistant_message, timestamp),
        )


def clear_history(user_id):
    with connect() as connection:
        connection.execute("DELETE FROM messages WHERE user_id=?", (int(user_id),))
        connection.execute("DELETE FROM summaries WHERE user_id=?", (int(user_id),))


def get_name(user_id):
    with connect() as connection:
        row = connection.execute(
            "SELECT name FROM user_profiles WHERE user_id=?",
            (int(user_id),),
        ).fetchone()
    return row[0] if row else None


def save_name(user_id, name):
    name = name.strip()
    if not name or len(name) > 80 or "\n" in name or "\r" in name:
        raise ValueError("Name must be 1 to 80 characters on one line")
    with connect() as connection:
        connection.execute(
            """INSERT INTO user_profiles (user_id, name) VALUES (?, ?)
               ON CONFLICT(user_id) DO UPDATE SET name=excluded.name""",
            (int(user_id), name),
        )
