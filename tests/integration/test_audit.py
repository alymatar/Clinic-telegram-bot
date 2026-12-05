import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from app.repositories import audit


class AuditLogTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Path(self.temp_dir.name) / "clinic.sqlite3"
        self.connection = sqlite3.connect(self.database)
        audit.ensure_schema(self.connection)

    def tearDown(self):
        self.connection.close()
        self.temp_dir.cleanup()

    def test_record_event_stores_structured_metadata(self):
        with self.connection:
            audit.record_event(self.connection, actor_type="patient", actor_id="123",
                               action="appointment.booked", entity_type="appointment", entity_id="7",
                               new_values={"date": "2026-12-01", "time": "10:30"},
                               metadata={"source": "telegram"})
        row = self.connection.execute(
            "SELECT actor_type, actor_id, action, entity_type, entity_id, new_values, metadata FROM audit_logs"
        ).fetchone()
        self.assertEqual(row[:5], ("patient", "123", "appointment.booked", "appointment", "7"))
        self.assertIn('"date": "2026-12-01"', row[5])
        self.assertIn('"source": "telegram"', row[6])

    def test_audit_rows_cannot_be_updated_or_deleted(self):
        with self.connection:
            audit.record_event(self.connection, actor_type="system", action="test.event", entity_type="test")
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute("UPDATE audit_logs SET status='changed' WHERE id=1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute("DELETE FROM audit_logs WHERE id=1")

    def test_list_events_filters_and_limits_results(self):
        with self.connection:
            audit.record_event(self.connection, actor_type="patient", actor_id="123",
                               action="appointment.booked", entity_type="appointment", entity_id="7",
                               metadata={"source": "telegram"})
        with patch.object(audit, "DATABASE_PATH", self.database):
            rows = audit.list_events(actor_id="123", entity_type="appointment", limit=1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["metadata"], {"source": "telegram"})

    def test_limit_is_capped(self):
        with patch.object(audit, "DATABASE_PATH", self.database):
            self.assertEqual(audit.list_events(limit=9999), [])


if __name__ == "__main__":
    unittest.main()
