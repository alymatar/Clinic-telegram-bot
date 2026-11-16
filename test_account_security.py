import threading
import unittest
import psycopg
from unittest.mock import patch

from database.testing import reset_tables
import appointments
from database.connection import connect


class PatientAccountSecurityTests(unittest.TestCase):
    def setUp(self):
        reset_tables("reminders_sent", "bookings", "pending_appointment_actions",
                     "pending_profile_updates", "handoffs", "patient_accounts", "patients", "audit_logs")

    def scalar(self, query, params=()):
        with connect() as connection:
            return connection.execute(query, params).fetchone()[0]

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
            appointments.revoke_telegram_account(10001, actor_id="clinic_operator",
                                                  reason="+201000000001")
        self.assertTrue(appointments.revoke_telegram_account(
            10001, actor_id="clinic_operator", reason="account_compromised"))
        self.assertEqual(appointments.get_patient(10001)["status"], "revoked")
        self.assertEqual(appointments.set_patient(
            10001, "Attacker", "+201000000009")["status"], "not_saved")
        self.assertEqual(appointments.get_patient(10001)["status"], "revoked")
        self.assertNotEqual(appointments.ensure_telegram_account(10001)["status"], "active")
        self.assertEqual(self.scalar(
            """SELECT COUNT(*) FROM audit_logs WHERE action IN
               ('account.revoked','account.access_denied','account.link_rejected')"""), 3)

    def test_cross_account_appointment_access_is_denied_and_audited(self):
        appointments.set_patient(10001, "Ahmed", "+201000000001")
        appointments.set_patient(10002, "Mohamed", "+201000000002")
        account_id = appointments.ensure_telegram_account(10001)["account_id"]
        with appointments._conn() as connection:
            connection.execute(
                """INSERT INTO bookings(name, phone, day, slot, created, user_id, account_id)
                   VALUES(?,?,?,?,?,?,?)""",
                ("Ahmed", "+201000000001", "2099-01-01", "10:00",
                 "2026-01-01T00:00:00", "10001", account_id))
        row, error = appointments._my_upcoming_booking(10002, 1)
        self.assertIsNone(row)
        self.assertEqual(error["status"], "not_done")
        self.assertEqual(self.scalar(
            "SELECT COUNT(*) FROM audit_logs WHERE action='patient.access_denied'"), 1)

    def test_account_and_linking_events_do_not_contain_phone_metadata(self):
        appointments.set_patient(10001, "Ahmed", "+201000000001")
        with connect() as connection:
            events = connection.execute(
                "SELECT action, metadata FROM audit_logs ORDER BY id").fetchall()
        actions = [event[0] for event in events]
        self.assertIn("account.created", actions)
        self.assertIn("account.linked", actions)
        account_events = [metadata for action, metadata in events
                          if action in {"account.created", "account.linked"}]
        self.assertTrue(all("+201000000001" not in str(metadata) for metadata in account_events))

    def test_concurrent_first_use_creates_one_account(self):
        barrier = threading.Barrier(6)
        results, errors = [], []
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
            thread.join(timeout=20)
        self.assertFalse(errors)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(self.scalar(
            "SELECT COUNT(*) FROM patient_accounts WHERE telegram_user_id='77777'"), 1)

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
            thread.join(timeout=20)
        self.assertFalse(errors)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM patient_accounts"), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM patients"), 1)
        self.assertEqual(self.scalar(
            "SELECT COUNT(*) FROM audit_logs WHERE action='account.linked'"), 1)

    def test_database_rejects_booking_with_mismatched_telegram_owner(self):
        appointments.set_patient(10001, "Ahmed", "+201000000001")
        account_id = appointments.ensure_telegram_account(10001)["account_id"]
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            with connect() as connection:
                connection.execute(
                    """INSERT INTO bookings(name, phone, day, slot, created, user_id, account_id)
                       VALUES(?,?,?,?,?,?,?)""",
                    ("Ahmed", "+201000000001", "2099-01-03", "10:00",
                     "2026-01-01T00:00:00", "10002", account_id),
                )

    def test_revoked_account_cannot_book_appointments(self):
        appointments.set_patient(10001, "Ahmed", "+201000000001")
        self.assertTrue(appointments.revoke_telegram_account(
            10001, actor_id="clinic_operator", reason="operator_revoked"))
        result = appointments.save_appointment(
            "Ahmed", "+201000000001", "2099-01-03", "10:00", 10001)
        self.assertEqual(result["status"], "not_saved")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM bookings"), 0)

    def test_booking_is_persisted_with_own_account_id(self):
        appointments.set_patient(10001, "Ahmed", "+201000000001")
        result = appointments.save_appointment(
            "Ahmed", "+201000000001", "2099-01-01", "10:00", 10001)
        self.assertEqual(result["status"], "saved")
        account_id = appointments.ensure_telegram_account(10001)["account_id"]
        with connect() as connection:
            row = connection.execute(
                "SELECT user_id, account_id FROM bookings WHERE id=?",
                (result["appointment_id"],)).fetchone()
        self.assertEqual(row, ("10001", account_id))

    def test_database_unique_constraint_rejects_concurrent_double_booking(self):
        appointments.set_patient(10001, "Ahmed", "+201000000001")
        appointments.set_patient(10002, "Mohamed", "+201000000002")
        barrier = threading.Barrier(2)
        call_lock = threading.Lock()
        call_count = [0]
        original_check = appointments.check_free_slots

        def synchronized_check(day, around=None):
            result = original_check(day, around)
            with call_lock:
                should_wait = call_count[0] < 2
                call_count[0] += 1
            if should_wait:
                barrier.wait(timeout=10)
            return result

        results, errors = [], []
        result_lock = threading.Lock()

        def book(user_id, name, phone):
            try:
                result = appointments.save_appointment(
                    name, phone, "2099-01-03", "10:00", user_id)
                with result_lock:
                    results.append(result)
            except Exception as error:
                with result_lock:
                    errors.append(error)

        with patch.object(appointments, "check_free_slots", side_effect=synchronized_check):
            threads = [
                threading.Thread(target=book, args=(10001, "Ahmed", "+201000000001")),
                threading.Thread(target=book, args=(10002, "Mohamed", "+201000000002")),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)

        self.assertFalse(errors)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual([item["status"] for item in results].count("saved"), 1)
        self.assertEqual([item["status"] for item in results].count("not_saved"), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM bookings"), 1)


if __name__ == "__main__":
    unittest.main()
