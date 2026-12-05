import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app.services import appointments


class PatientAccountSecurityTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Path(self.temp_dir.name) / "clinic.sqlite3"
        self.db_patch = patch.object(appointments, "DB", self.database)
        self.db_patch.start()

    def tearDown(self):
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def scalar(self, sql, params=()):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            return connection.execute(sql, params).fetchone()[0]

    def test_telegram_accounts_are_created_independently(self):
        first = appointments.ensure_telegram_account(10001)
        second = appointments.ensure_telegram_account(10002)
        self.assertEqual(first["status"], "active")
        self.assertEqual(second["status"], "active")
        self.assertNotEqual(first["account_id"], second["account_id"])
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM patient_accounts"), 2)

    def test_profile_is_linked_only_to_calling_telegram_account(self):
        appointments.set_patient(10001, "Ahmed", "+201000000001")
        appointments.set_patient(10002, "Mohamed", "+201000000001")
        self.assertEqual(appointments.get_patient(10001)["name"], "Ahmed")
        self.assertEqual(appointments.get_patient(10002)["name"], "Mohamed")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM patients"), 2)
        self.assertEqual(self.scalar("SELECT COUNT(DISTINCT patient_id) FROM patient_accounts"), 2)

    def test_repeated_profile_save_updates_same_patient_not_duplicate(self):
        appointments.set_patient(10001, "Ahmed", "+201000000001")
        appointments.set_patient(10001, "Ahmed Ali", "+201000000001")
        self.assertEqual(appointments.get_patient(10001)["name"], "Ahmed Ali")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM patients"), 1)

    def test_revoked_account_cannot_read_or_update_profile(self):
        appointments.set_patient(10001, "Ahmed", "+201000000001")
        with self.assertRaises(ValueError):
            appointments.revoke_telegram_account(
                10001, actor_id="clinic_operator", reason="+201000000001"
            )
        self.assertTrue(appointments.revoke_telegram_account(
            10001, actor_id="clinic_operator", reason="account_compromised"
        ))
        self.assertEqual(appointments.get_patient(10001)["status"], "revoked")
        result = appointments.set_patient(10001, "Attacker", "+201000000009")
        self.assertEqual(result["status"], "not_saved")
        self.assertEqual(appointments.get_patient(10001)["status"], "revoked")
        self.assertNotEqual(appointments.ensure_telegram_account(10001)["status"], "active")
        self.assertEqual(self.scalar(
            "SELECT COUNT(*) FROM audit_logs WHERE action IN ('account.revoked','account.access_denied','account.link_rejected')"
        ), 3)

    def test_cross_account_appointment_access_is_denied_and_audited(self):
        appointments.set_patient(10001, "Ahmed", "+201000000001")
        appointments.set_patient(10002, "Mohamed", "+201000000002")
        account_id = appointments.ensure_telegram_account(10001)["account_id"]
        with appointments._conn() as connection:
            connection.execute(
                """INSERT INTO bookings(name, phone, day, slot, created, user_id, account_id)
                   VALUES(?,?,?,?,?,?,?)""",
                ("Ahmed", "+201000000001", "2099-01-01", "10:00",
                 "2026-01-01T00:00:00", "10001", account_id),
            )
        row, error = appointments._my_upcoming_booking(10002, 1)
        self.assertIsNone(row)
        self.assertEqual(error["status"], "not_done")
        self.assertEqual(self.scalar(
            "SELECT COUNT(*) FROM audit_logs WHERE action='patient.access_denied'"
        ), 1)

    def test_account_and_linking_events_do_not_contain_phone_metadata(self):
        appointments.set_patient(10001, "Ahmed", "+201000000001")
        with closing(sqlite3.connect(self.database)) as connection, connection:
            events = connection.execute(
                "SELECT action, metadata FROM audit_logs ORDER BY id"
            ).fetchall()
        actions = [event[0] for event in events]
        self.assertIn("account.created", actions)
        self.assertIn("account.linked", actions)
        account_events = [metadata for action, metadata in events
                          if action in {"account.created", "account.linked"}]
        self.assertTrue(all("+201000000001" not in (metadata or "") for metadata in account_events))

    def test_legacy_migration_preserves_explicit_ownership_and_not_phone_matches(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(
                """CREATE TABLE patients (
                    user_id TEXT PRIMARY KEY, name TEXT NOT NULL,
                    phone TEXT NOT NULL, updated TEXT NOT NULL)"""
            )
            connection.execute(
                "INSERT INTO patients VALUES(?,?,?,?)",
                ("10001", "Ahmed", "+201000000001", "2026-01-01T00:00:00"),
            )
            connection.execute(
                """CREATE TABLE bookings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL, phone TEXT NOT NULL,
                    day TEXT NOT NULL, slot TEXT NOT NULL, created TEXT NOT NULL,
                    user_id TEXT, UNIQUE(day, slot))"""
            )
            connection.execute(
                "INSERT INTO bookings(name,phone,day,slot,created,user_id) VALUES(?,?,?,?,?,?)",
                ("Ahmed", "+201000000001", "2099-01-01", "10:00", "2026-01-01T00:00:00", "10001"),
            )
            connection.execute(
                "INSERT INTO bookings(name,phone,day,slot,created,user_id) VALUES(?,?,?,?,?,NULL)",
                ("Unknown", "+201000000001", "2099-01-02", "10:00", "2026-01-01T00:00:00"),
            )

        self.assertEqual(appointments.get_patient(10001)["name"], "Ahmed")
        with closing(sqlite3.connect(self.database)) as connection, connection:
            rows = connection.execute(
                "SELECT user_id, account_id FROM bookings ORDER BY id"
            ).fetchall()
            tables = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
        self.assertIsNotNone(rows[0][1])
        self.assertIsNone(rows[1][1])
        self.assertNotIn("patients_legacy", tables)

    def test_concurrent_first_use_creates_one_account(self):
        barrier = threading.Barrier(6)
        results = []
        errors = []
        lock = threading.Lock()

        def worker():
            try:
                barrier.wait()
                result = appointments.ensure_telegram_account(77777)
                with lock:
                    results.append(result["account_id"])
            except Exception as error:
                with lock:
                    errors.append(error)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        self.assertFalse(errors)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(self.scalar(
            "SELECT COUNT(*) FROM patient_accounts WHERE telegram_user_id='77777'"
        ), 1)


    def test_concurrent_profile_creation_links_one_patient_record(self):
        barrier = threading.Barrier(5)
        errors = []
        lock = threading.Lock()

        def worker(index):
            try:
                barrier.wait()
                appointments.set_patient(88888, "Patient " + str(index), "+201000000001")
            except Exception as error:
                with lock:
                    errors.append(error)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        self.assertFalse(errors)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM patient_accounts"), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM patients"), 1)
        self.assertEqual(self.scalar(
            "SELECT COUNT(*) FROM audit_logs WHERE action='account.linked'"
        ), 1)

    def test_booking_is_persisted_with_own_account_id(self):
        result = appointments.save_appointment(
            "Ahmed", "+201000000001", "2099-01-01", "10:00", 10001
        )
        self.assertEqual(result["status"], "saved")
        account_id = appointments.ensure_telegram_account(10001)["account_id"]
        with closing(sqlite3.connect(self.database)) as connection, connection:
            row = connection.execute(
                "SELECT user_id, account_id FROM bookings WHERE id=?",
                (result["appointment_id"],),
            ).fetchone()
        self.assertEqual(row, ("10001", account_id))


    def test_legacy_booking_schema_without_user_id_is_migrated_safely(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(
                """CREATE TABLE patients (
                    user_id TEXT PRIMARY KEY, name TEXT NOT NULL,
                    phone TEXT NOT NULL, updated TEXT NOT NULL)"""
            )
            connection.execute(
                "INSERT INTO patients VALUES(?,?,?,?)",
                ("10001", "Ahmed", "+201000000001", "2026-01-01T00:00:00"),
            )
            connection.execute(
                """CREATE TABLE bookings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL, phone TEXT NOT NULL,
                    day TEXT NOT NULL, slot TEXT NOT NULL, created TEXT NOT NULL,
                    UNIQUE(day, slot))"""
            )
            connection.execute(
                "INSERT INTO bookings(name,phone,day,slot,created) VALUES(?,?,?,?,?)",
                ("Ahmed", "+201000000001", "2099-01-01", "10:00", "2026-01-01T00:00:00"),
            )

        self.assertEqual(appointments.get_patient(10001)["name"], "Ahmed")
        with closing(sqlite3.connect(self.database)) as connection, connection:
            rows = connection.execute(
                "SELECT user_id, account_id FROM bookings"
            ).fetchall()
            columns = {row[1] for row in connection.execute("PRAGMA table_info(bookings)")}
        self.assertIn("user_id", columns)
        self.assertIn("account_id", columns)
        self.assertEqual(rows, [(None, None)])


if __name__ == "__main__":
    unittest.main()
