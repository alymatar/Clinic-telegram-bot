import threading
import unittest
from datetime import datetime
from unittest.mock import patch

from database.testing import reset_tables
import appointments
from conversation_store import add_exchange, clear_history, get_history, get_memory, get_name, save_name, save_summary
from database.connection import connect


class PostgreSQLAppointmentWorkflowTests(unittest.TestCase):
    def setUp(self):
        reset_tables("reminders_sent", "bookings", "pending_appointment_actions",
                     "pending_profile_updates", "handoffs", "patient_accounts", "patients", "audit_logs")
        appointments.set_patient(70001, "Test Patient", "+201000000007")

    def test_booking_requires_confirmation_and_is_consumed_once(self):
        prepared = appointments.prepare_save_appointment(
            70001, "Test Patient", "+201000000007", "2099-01-03", "10:00")
        self.assertEqual(prepared["status"], "confirmation_required")
        pending = appointments.get_pending_action(70001)
        self.assertEqual(pending["action"], "book")

        result = appointments.confirm_pending_action(70001)
        self.assertEqual(result["status"], "saved")
        self.assertEqual(appointments.confirm_pending_action(70001)["status"], "no_pending_action")
        with connect() as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM bookings WHERE account_id=?",
                (appointments.ensure_telegram_account(70001)["account_id"],),
            ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_confirmation_recovers_if_booking_commits_before_acknowledgement(self):
        prepared = appointments.prepare_save_appointment(
            70001, "Test Patient", "+201000000007", "2099-01-03", "10:00")
        self.assertEqual(prepared["status"], "confirmation_required")
        original_save = appointments.save_appointment

        def save_then_crash(*args, **kwargs):
            result = original_save(*args, **kwargs)
            self.assertEqual(result["status"], "saved")
            raise RuntimeError("simulated process failure after booking commit")

        with patch.object(appointments, "save_appointment", side_effect=save_then_crash):
            with self.assertRaisesRegex(RuntimeError, "simulated process failure"):
                appointments.confirm_pending_action(70001)

        self.assertEqual(self._booking_count(), 1)
        self.assertIsNotNone(appointments.get_pending_action(70001))
        recovered = appointments.confirm_pending_action(70001)
        self.assertEqual(recovered["status"], "saved")
        self.assertEqual(self._booking_count(), 1)
        self.assertIsNone(appointments.get_pending_action(70001))

    def test_concurrent_confirmation_executes_pending_booking_once(self):
        prepared = appointments.prepare_save_appointment(
            70001, "Test Patient", "+201000000007", "2099-01-03", "10:30")
        self.assertEqual(prepared["status"], "confirmation_required")
        barrier = threading.Barrier(2)
        results, errors = [], []
        lock = threading.Lock()

        def worker():
            try:
                barrier.wait()
                result = appointments.confirm_pending_action(70001)
                with lock:
                    results.append(result["status"])
            except Exception as error:
                with lock:
                    errors.append(error)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertFalse(errors)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertCountEqual(results, ["saved", "no_pending_action"])
        self.assertEqual(self._booking_count(), 1)

    def test_cancel_requires_confirmation_and_removes_only_owned_booking(self):
        booked = appointments.save_appointment(
            "Test Patient", "+201000000007", "2099-01-04", "10:30", 70001)
        self.assertEqual(booked["status"], "saved")
        prepared = appointments.prepare_cancel_appointment(70001, booked["appointment_id"])
        self.assertEqual(prepared["status"], "confirmation_required")
        result = appointments.confirm_pending_action(70001)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(self._booking_count(), 0)

    def test_simultaneous_handoffs_for_one_patient_are_deduplicated(self):
        barrier = threading.Barrier(5)
        results, errors = [], []
        lock = threading.Lock()

        def request_handoff(index):
            try:
                barrier.wait()
                result = appointments.create_handoff(
                    70001, "patient requested staff", "message " + str(index))
                with lock:
                    results.append(result["handoff_id"])
            except Exception as error:
                with lock:
                    errors.append(error)

        threads = [threading.Thread(target=request_handoff, args=(i,)) for i in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertFalse(errors)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(set(results)), 1)
        with connect() as connection:
            count = connection.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0]
        self.assertEqual(count, 1)

    def test_urgent_handoff_escalation_requeues_staff_notification(self):
        first = appointments.create_handoff(70001, "general request", "initial message")
        self.assertEqual(first["status"], "queued")
        appointments.mark_handoff_notified(first["handoff_id"])

        escalated = appointments.create_handoff(
            70001, "urgent pain escalation", "severe pain", urgent=True)
        self.assertEqual(escalated["status"], "queued")
        self.assertEqual(escalated["handoff_id"], first["handoff_id"])
        with connect() as connection:
            row = connection.execute(
                "SELECT urgent, notified, reason, last_message FROM handoffs WHERE id=?",
                (first["handoff_id"],),
            ).fetchone()
        self.assertEqual(row, (True, False, "urgent pain escalation", "severe pain"))

    def test_slots_never_extend_past_closing_time(self):
        with patch.dict("os.environ", {
            "CLINIC_OPEN_HOUR": "10",
            "CLINIC_CLOSE_HOUR": "11",
            "CLINIC_SLOT_MINUTES": "40",
            "CLINIC_CLOSED_DAYS": "fri",
        }):
            self.assertEqual(appointments._all_slots(), ["10:00"])

    def test_reminder_recipient_comes_from_linked_telegram_account(self):
        booked = appointments.save_appointment(
            "Test Patient", "+201000000007", "2099-01-03", "10:00", 70001)
        self.assertEqual(booked["status"], "saved")
        with connect() as connection:
            connection.execute(
                "UPDATE bookings SET user_id='wrong-recipient', created=? WHERE id=?",
                ("2099-01-01T00:00:00", booked["appointment_id"]),
            )
        with patch.object(appointments, "now", return_value=datetime(2099, 1, 2, 11, 0)):
            reminders = appointments.due_reminders()
        self.assertEqual(len(reminders), 1)
        self.assertEqual(reminders[0]["user_id"], "70001")

    def _booking_count(self):
        with connect() as connection:
            return connection.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]


class PostgreSQLConversationStoreTests(unittest.TestCase):
    def setUp(self):
        reset_tables("messages", "summaries", "user_profiles")

    def test_conversation_history_is_isolated_by_telegram_user(self):
        add_exchange(1001, "hello from one", "reply one")
        add_exchange(1002, "hello from two", "reply two")
        self.assertEqual(get_history(1001), [
            {"role": "user", "content": "hello from one"},
            {"role": "assistant", "content": "reply one"},
        ])
        self.assertEqual(get_history(1002), [
            {"role": "user", "content": "hello from two"},
            {"role": "assistant", "content": "reply two"},
        ])

    def test_summary_is_saved_and_history_can_be_cleared(self):
        add_exchange(1001, "first", "first reply")
        add_exchange(1001, "second", "second reply")
        with connect() as connection:
            upto_id = connection.execute(
                "SELECT MAX(id) FROM messages WHERE user_id=?", (1001,)
            ).fetchone()[0]
        save_name(1001, "Saved Name")
        save_name(1001, "Updated Name")
        save_summary(1001, "Patient asked about opening hours.", upto_id)
        summary, recent, older = get_memory(1001)
        self.assertEqual(summary, "Patient asked about opening hours.")
        self.assertTrue(recent)
        self.assertEqual(older, [])
        clear_history(1001)
        self.assertEqual(get_history(1001), [])
        self.assertEqual(get_memory(1001)[0], "")
        self.assertEqual(get_name(1001), "Updated Name")

    def test_display_name_validation(self):
        for invalid in ("", "  ", "x" * 81, "two\nlines"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                save_name(1001, invalid)


if __name__ == "__main__":
    unittest.main()
