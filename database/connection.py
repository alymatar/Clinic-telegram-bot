"""PostgreSQL DB-API compatibility helpers backed by the shared SQLAlchemy pool."""
from contextlib import contextmanager
import re

from database.session import get_engine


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
        self._connection = get_engine().raw_connection()

    def execute(self, query, params=()):
        return self._connection.execute(sql(query), params)

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()

    def close(self):
        # SQLAlchemy's DBAPI proxy returns this physical connection to its pool.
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
    return Connection()


@contextmanager
def connection_scope():
    with connect() as connection:
        yield connection
