import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app.services import appointments


class PatientProfileAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Path(self.temp_dir.name) / "clinic.sqlite3"
        self.db_patch = patch.object(appointments, "DB", self.database)
        self.db_patch.start()

    def tearDown(self):
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def read_profile_events(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            return connection.execute(
                """SELECT action, old_values, new_values, metadata
                   FROM audit_logs
                   WHERE entity_type='patient'
                   ORDER BY id"""
            ).fetchall()

    def test_profile_update_records_actual_old_and_new_values(self):
        appointments.set_patient("telegram-123", "Old Name", "+201000000001")
        appointments.set_patient("telegram-123", "New Name", "+201000000001")

        events = self.read_profile_events()
        self.assertEqual(len(events), 2)
        action, old_values, new_values, metadata = events[-1]
        self.assertEqual(action, "patient.profile_updated")
        self.assertEqual(old_values, '{"name": "Old Name"}')
        self.assertEqual(new_values, '{"name": "New Name"}')
        self.assertEqual(metadata, '{"changed_fields": ["name"]}')

    def test_phone_update_records_only_the_changed_phone(self):
        appointments.set_patient("telegram-123", "Patient Name", "+201000000001")
        appointments.set_patient("telegram-123", "Patient Name", "+201000000002")

        _, old_values, new_values, metadata = self.read_profile_events()[-1]
        self.assertEqual(old_values, '{"phone": "+201000000001"}')
        self.assertEqual(new_values, '{"phone": "+201000000002"}')
        self.assertEqual(metadata, '{"changed_fields": ["phone"]}')

    def test_profile_creation_records_new_values_without_old_values(self):
        appointments.set_patient("telegram-123", "Patient Name", "+201000000001")

        _, old_values, new_values, metadata = self.read_profile_events()[0]
        self.assertIsNone(old_values)
        self.assertEqual(new_values, '{"name": "Patient Name", "phone": "+201000000001"}')
        self.assertEqual(metadata, '{"changed_fields": ["name", "phone"]}')


if __name__ == "__main__":
    unittest.main()
