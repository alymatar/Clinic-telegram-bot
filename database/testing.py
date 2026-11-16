"""Safety helpers for PostgreSQL integration tests."""
import os
from urllib.parse import unquote, urlsplit

from database.connection import connect


def reset_tables(*table_names):
    """Reset only an explicitly named test database, never a production DB."""
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is required for PostgreSQL integration tests")
    database_name = unquote(urlsplit(url).path.lstrip("/").split("?", 1)[0])
    if not database_name.endswith("_test") and os.getenv("ALLOW_DESTRUCTIVE_TEST_DATABASE") != "1":
        raise RuntimeError(
            "Refusing to truncate tables: use a database whose name ends in '_test', "
            "or explicitly set ALLOW_DESTRUCTIVE_TEST_DATABASE=1 for a disposable database."
        )
    if not table_names or any(not name.replace("_", "").isalnum() for name in table_names):
        raise ValueError("Provide one or more valid table names")
    names = ", ".join(table_names)
    with connect() as connection:
        connection.execute("TRUNCATE " + names + " RESTART IDENTITY CASCADE")
