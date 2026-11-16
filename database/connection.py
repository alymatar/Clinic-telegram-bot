"""PostgreSQL DB-API compatibility helpers for the clinic repositories."""
from contextlib import contextmanager
import os
import re

import psycopg
from psycopg.rows import tuple_row


def _database_url():
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is required")
    if url.startswith("postgresql+psycopg://"):
        return url.replace("postgresql+psycopg://", "postgresql://", 1)
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://"):]
    if not url.startswith("postgresql://"):
        raise RuntimeError("DATABASE_URL must be a PostgreSQL URL")
    return url


def sql(query):
    """Translate qmark placeholders and SQLite INSERT OR IGNORE syntax."""
    ignored = bool(re.match(r"^\\s*INSERT\\s+OR\\s+IGNORE\\s+INTO\\b",
                            query, flags=re.IGNORECASE))
    if ignored:
        query = re.sub(r"^\\s*INSERT\\s+OR\\s+IGNORE\\s+INTO\\b",
                       "INSERT INTO", query, count=1, flags=re.IGNORECASE)
        query = query.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    return query.replace("?", "%s")


class Connection:
    def __init__(self):
        self._connection = psycopg.connect(
            _database_url(),
            application_name="telegram-clinic-bot",
            row_factory=tuple_row,
        )

    def execute(self, query, params=()):
        return self._connection.execute(sql(query), params)

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()

    def close(self):
        self._connection.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()
        return False


def connect():
    """Open a connection; use with-statement to guarantee transaction cleanup."""
    return Connection()


@contextmanager
def connection_scope():
    with connect() as connection:
        yield connection
