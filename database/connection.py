"""PostgreSQL DB-API helper backed by the shared SQLAlchemy connection pool."""
from contextlib import contextmanager

from database.session import get_engine


def sql(query):
    """Translate DB-API qmark placeholders to psycopg placeholders."""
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
