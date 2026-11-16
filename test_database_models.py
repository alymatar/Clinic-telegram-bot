import unittest

from database.base import Base
from database import models  # noqa: F401


class DatabaseModelTests(unittest.TestCase):
    def test_all_application_tables_are_registered(self):
        expected = {
            "patients", "patient_accounts", "bookings", "reminders_sent", "handoffs",
            "pending_appointment_actions", "pending_profile_updates", "audit_logs",
            "telegram_processed_updates", "llm_usage_events", "messages", "summaries",
            "user_profiles",
        }
        self.assertEqual(set(Base.metadata.tables), expected)

    def test_patient_account_ownership_constraints_exist(self):
        accounts = Base.metadata.tables["patient_accounts"]
        self.assertTrue(accounts.columns["telegram_user_id"].unique)
        self.assertTrue(accounts.columns["patient_id"].unique)

    def test_booking_slot_is_unique_and_ownership_is_required(self):
        bookings = Base.metadata.tables["bookings"]
        self.assertFalse(bookings.columns["user_id"].nullable)
        self.assertFalse(bookings.columns["account_id"].nullable)
        unique_columns = {
            tuple(column.name for column in constraint.columns)
            for constraint in bookings.constraints
            if constraint.__class__.__name__ == "UniqueConstraint"
        }
        self.assertIn(("day", "slot"), unique_columns)

    def test_booking_owner_is_a_composite_foreign_key(self):
        bookings = Base.metadata.tables["bookings"]
        owner_fk = next(
            fk for fk in bookings.foreign_key_constraints
            if fk.name == "fk_bookings_account_telegram_owner"
        )
        self.assertEqual(
            [column.name for column in owner_fk.columns],
            ["account_id", "user_id"],
        )
        self.assertEqual(
            [element.column.name for element in owner_fk.elements],
            ["id", "telegram_user_id"],
        )

    def test_audit_log_is_not_coupled_to_patient_foreign_keys(self):
        audit = Base.metadata.tables["audit_logs"]
        self.assertEqual(len(list(audit.foreign_keys)), 0)


if __name__ == "__main__":
    unittest.main()
