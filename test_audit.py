import unittest

import psycopg

import audit
from database.connection import connect


class AuditLogTests(unittest.TestCase):
    def setUp(self):
        with connect() as connection:
            connection.execute("TRUNCATE audit_logs RESTART IDENTITY")

    def test_record_event_stores_structured_metadata(self):
        with connect() as connection:
            audit.record_event(
                connection, actor_type="patient", actor_id="123",
                action="appointment.booked", entity_type="appointment", entity_id="7",
                new_values={"date": "2026-12-01", "time": "10:30"},
                metadata={"source": "telegram"})
        with connect() as connection:
            row = connection.execute(
                """SELECT actor_type, actor_id, action, entity_type, entity_id,
                          new_values, metadata FROM audit_logs"""
            ).fetchone()
        self.assertEqual(row[:5], ("patient", "123", "appointment.booked", "appointment", "7"))
        self.assertEqual(row[5], {"date": "2026-12-01", "time": "10:30"})
        self.assertEqual(row[6], {"source": "telegram"})

    def test_audit_rows_cannot_be_updated_or_deleted(self):
        with connect() as connection:
            audit.record_event(connection, actor_type="system", action="test.event", entity_type="test")
        with self.assertRaises(psycopg.errors.RaiseException):
            with connect() as connection:
                connection.execute("UPDATE audit_logs SET status='changed' WHERE id=1")
        with self.assertRaises(psycopg.errors.RaiseException):
            with connect() as connection:
                connection.execute("DELETE FROM audit_logs WHERE id=1")

    def test_list_events_filters_and_limits_results(self):
        with connect() as connection:
            audit.record_event(
                connection, actor_type="patient", actor_id="123",
                action="appointment.booked", entity_type="appointment", entity_id="7",
                metadata={"source": "telegram"})
        rows = audit.list_events(actor_id="123", entity_type="appointment", limit=1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["metadata"], {"source": "telegram"})

    def test_limit_is_capped(self):
        self.assertEqual(audit.list_events(limit=9999), [])


if __name__ == "__main__":
    unittest.main()
