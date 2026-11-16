"""PostgreSQL connection helpers for the application's SQL repositories.

Application code uses DB-API style qmark placeholders. This module translates
those placeholders to psycopg's format. Alembic owns schema creation.
"""
from contextlib import contextmanager
import os
import re

import psycopg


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


def connect():
    return psycopg.connect(_database_url(), application_name="telegram-clinic-bot")


@contextmanager
def connection_scope():
    connection = connect()
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def sql(query):
    """Translate qmark placeholders and SQLite INSERT OR IGNORE syntax."""
    ignored = bool(re.match(r"^\\s*INSERT\\s+OR\\s+IGNORE\\s+INTO\\b",
                            query, flags=re.IGNORECASE))
    if ignored:
        query = re.sub(r"^\\s*INSERT\\s+OR\\s+IGNORE\\s+INTO\\b",
                       "INSERT INTO", query, count=1, flags=re.IGNORECASE)
        query = query.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    return query.replace("?", "%s")
