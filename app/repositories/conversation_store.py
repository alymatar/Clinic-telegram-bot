import sqlite3
from contextlib import contextmanager
from pathlib import Path

from app.database.paths import CONVERSATION_DATABASE_PATH as DATABASE_PATH
import os

def _env_int(name, default):
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def memory_tokens():
    return _env_int("MEMORY_TOKENS", 2500)


KEEP_MESSAGES_IN_DB = 300   


def est_tokens(text):
    """estimate tokens"""
    return len(str(text)) // 3 + 4


@contextmanager
def connect():
    from app.database.connection import connect_sqlite
    connection = connect_sqlite(DATABASE_PATH)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS summaries (
            user_id INTEGER PRIMARY KEY,
            summary TEXT NOT NULL,
            upto_id INTEGER NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS user_profiles (
            user_id INTEGER PRIMARY KEY,
            name TEXT NOT NULL
        )
        """
    )
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def get_memory(user_id):
    """Return (summary, recent, older):
    summary = short summary of the oldest part of the chat
    recent  = newest messages that fit in the token budget
    older   = messages that no longer fit AND are not summarized yet """
    with connect() as connection:
        rows = connection.execute(
            "SELECT id, role, content FROM messages WHERE user_id = ? ORDER BY id",
            (user_id,),
        ).fetchall()
        s = connection.execute(
            "SELECT summary, upto_id FROM summaries WHERE user_id = ?", (user_id,)
        ).fetchone()
    summary, upto_id = (s[0], s[1]) if s else ("", 0)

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
    older = [r for r in rows if upto_id < r[0] < first_recent_id]
    as_msgs = lambda rs: [{"id": r[0], "role": r[1], "content": r[2]} for r in rs]
    return summary, as_msgs(recent), as_msgs(older)


def get_history(user_id):
    _, recent, _ = get_memory(user_id)
    return [{"role": m["role"], "content": m["content"]} for m in recent]


def save_summary(user_id, summary, upto_id):
    with connect() as connection:
        connection.execute(
            "INSERT INTO summaries (user_id, summary, upto_id) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET summary = excluded.summary, upto_id = excluded.upto_id",
            (user_id, summary.strip(), upto_id),
        )
        # keep the database small: drop old messages that are already inside the summary
        connection.execute(
            "DELETE FROM messages WHERE user_id = ? AND id <= ? AND id NOT IN "
            "(SELECT id FROM messages WHERE user_id = ? ORDER BY id DESC LIMIT ?)",
            (user_id, upto_id, user_id, KEEP_MESSAGES_IN_DB),
        )


def add_exchange(user_id, user_message, assistant_message):
    with connect() as connection:
        connection.executemany(
            "INSERT INTO messages (user_id, role, content) VALUES (?, ?, ?)",
            [
                (user_id, "user", user_message),
                (user_id, "assistant", assistant_message),
            ],
        )


def clear_history(user_id):
    with connect() as connection:
        connection.execute("DELETE FROM messages WHERE user_id = ?", (user_id,))
        connection.execute("DELETE FROM summaries WHERE user_id = ?", (user_id,))


def get_name(user_id):
    with connect() as connection:
        row = connection.execute(
            "SELECT name FROM user_profiles WHERE user_id = ?",
            (user_id,),
        ).fetchone()

    if row is None:
        return None
    return row[0]


def save_name(user_id, name):
    name = name.strip()
    if not name or len(name) > 80 or "\n" in name or "\r" in name:
        raise ValueError("Name must be 1 to 80 characters on one line")

    with connect() as connection:
        connection.execute(
            "INSERT INTO user_profiles (user_id, name) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET name = excluded.name",
            (user_id, name),
        )
