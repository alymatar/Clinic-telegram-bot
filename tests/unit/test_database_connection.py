import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.database.connection import connect_sqlite


class SQLiteConnectionTests(unittest.TestCase):
    def test_creates_parent_directory_and_database(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = Path(temporary_directory) / "nested" / "clinic.sqlite3"
            connection = connect_sqlite(database)
            try:
                self.assertTrue(database.is_file())
                connection.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY)")
                connection.commit()
            finally:
                connection.close()

    def test_applies_busy_timeout(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            connection = connect_sqlite(Path(temporary_directory) / "clinic.sqlite3", timeout=12)
            try:
                self.assertEqual(connection.execute("PRAGMA busy_timeout").fetchone()[0], 12000)
            finally:
                connection.close()

    def test_foreign_keys_are_opt_in_and_enabled_when_requested(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = Path(temporary_directory) / "clinic.sqlite3"
            connection = connect_sqlite(database, foreign_keys=True)
            try:
                self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            finally:
                connection.close()

            connection = connect_sqlite(database)
            try:
                self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 0)
            finally:
                connection.close()

    def test_supports_in_memory_database(self):
        connection = connect_sqlite(":memory:")
        try:
            self.assertEqual(connection.execute("SELECT 1").fetchone()[0], 1)
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
