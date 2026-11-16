import os
import json
import psycopg
from dotenv import load_dotenv
from datetime import datetime, date as date_cls, timedelta
from database.connection import connect
from audit import record_event, log_event

load_dotenv(override=True)
def now():
    """Current time in the clinic's timezone (CLINIC_TIMEZONE in .env, default Cairo)."""
    name = os.getenv("CLINIC_TIMEZONE", "Africa/Cairo").strip()
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(name)).replace(tzinfo=None)
    except Exception:   # tzdata missing on Windows: pip install tzdata
        return datetime.now()


DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _settings():
    """Read clinic hours from .env every time, so a change needs only a restart."""
    open_h = int(os.getenv("CLINIC_OPEN_HOUR", "10"))
    close_h = int(os.getenv("CLINIC_CLOSE_HOUR", "21"))
    slot = int(os.getenv("CLINIC_SLOT_MINUTES", "30"))
    closed = {
        DAYS.index(x.strip().lower()[:3])
        for x in os.getenv("CLINIC_CLOSED_DAYS", "fri").split(",")
        if x.strip()
    }
    if not (0 <= open_h < close_h <= 24) or slot <= 0:
        raise ValueError("Check CLINIC_OPEN_HOUR / CLINIC_CLOSE_HOUR / CLINIC_SLOT_MINUTES in .env")
    return open_h, close_h, slot, closed


def _conn():
    """Open a PostgreSQL connection; schema is managed by Alembic."""
    return connect()


def _normalize_telegram_user_id(user_id):
    if isinstance(user_id, bool) or user_id is None:
        raise ValueError("A Telegram user ID is required")
    value = str(user_id).strip()
    if not value or len(value) > 64 or any(ord(ch) < 32 for ch in value):
        raise ValueError("A valid Telegram user ID is required")
    return value


def _get_or_create_account(connection, user_id):
    telegram_user_id = _normalize_telegram_user_id(user_id)
    created_at = now().isoformat(timespec="seconds")
    cursor = connection.execute(
        """INSERT INTO patient_accounts(telegram_user_id, status, created_at)
           VALUES (?, 'active', ?) ON CONFLICT (telegram_user_id) DO NOTHING""",
        (telegram_user_id, created_at),
    )
    row = connection.execute(
        "SELECT id, status, patient_id FROM patient_accounts WHERE telegram_user_id=? FOR UPDATE",
        (telegram_user_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError("Telegram account could not be created or loaded")
    if cursor.rowcount == 1:
        record_event(
            connection, actor_type="telegram", actor_id=telegram_user_id,
            action="account.created", entity_type="telegram_account",
            entity_id=str(row[0]), metadata={"identity_source": "telegram_user_id"},
        )
    return {"account_id": row[0], "status": row[1], "patient_id": row[2]}

def ensure_telegram_account(user_id):
    """Create an account for a private Telegram identity, or report its status."""
    with _conn() as c:
        account = _get_or_create_account(c, user_id)
        if account["status"] != "active":
            record_event(
                c, actor_type="telegram", actor_id=str(user_id),
                action="account.access_denied", entity_type="telegram_account",
                entity_id=str(account["account_id"]), status="denied",
                metadata={"reason": "account_revoked"},
            )
        return {"status": account["status"], "account_id": account["account_id"]}


def revoke_telegram_account(user_id, *, actor_id, reason="operator_revoked"):
    """Revoke a Telegram account. Internal operator action; not exposed as a bot command."""
    telegram_user_id = _normalize_telegram_user_id(user_id)
    actor = str(actor_id or "").strip()
    reason_code = str(reason or "").strip()
    if not actor:
        raise ValueError("An operator actor_id is required")
    if reason_code not in {"account_compromised", "patient_requested", "operator_revoked", "other"}:
        raise ValueError("reason must be an approved account-revocation code")
    with _conn() as c:
        row = c.execute(
            "SELECT id, status FROM patient_accounts WHERE telegram_user_id=? FOR UPDATE",
            (telegram_user_id,),
        ).fetchone()
        if not row or row[1] == "revoked":
            return False
        c.execute(
            "UPDATE patient_accounts SET status='revoked', revoked_at=? WHERE id=? AND status='active'",
            (now().isoformat(timespec="seconds"), row[0]),
        )
        record_event(
            c, actor_type="operator", actor_id=actor,
            action="account.revoked", entity_type="telegram_account",
            entity_id=str(row[0]), status="success",
            metadata={"reason": reason_code},
        )
        return True


def _active_account_id(connection, user_id):
    telegram_user_id = _normalize_telegram_user_id(user_id)
    row = connection.execute(
        "SELECT id, status FROM patient_accounts WHERE telegram_user_id=?",
        (telegram_user_id,),
    ).fetchone()
    if not row or row[1] != "active":
        return None
    return row[0]


def get_patient(user_id):
    """Return only the patient profile linked to this active Telegram account."""
    telegram_user_id = _normalize_telegram_user_id(user_id)
    with _conn() as c:
        account = c.execute(
            "SELECT id, patient_id, status FROM patient_accounts WHERE telegram_user_id=?",
            (telegram_user_id,),
        ).fetchone()
        if account and account[2] != "active":
            return {"status": "revoked"}
        if not account or account[1] is None:
            return {"status": "none", "note": "No saved profile yet. Ask the patient for full name and phone."}
        row = c.execute(
            "SELECT name, phone FROM patients WHERE id=?",
            (account[1],),
        ).fetchone()
    if not row:
        return {"status": "none", "note": "No saved profile yet. Ask the patient for full name and phone."}
    return {"status": "found", "name": row[0], "phone": row[1]}


def set_patient(user_id, name, phone):
    telegram_user_id = _normalize_telegram_user_id(user_id)
    name = str(name or "").strip()
    phone = str(phone or "").strip()
    phone_digits = sum(ch.isdigit() for ch in phone)
    if len(name) < 2 or len(name) > 100 or phone_digits < 7 or phone_digits > 15:
        return {"status": "not_saved", "reason": "need a name of 2 to 100 characters and a phone with 7 to 15 digits"}

    with _conn() as c:
        account = _get_or_create_account(c, telegram_user_id)
        if account["status"] != "active":
            record_event(
                c, actor_type="telegram", actor_id=telegram_user_id,
                action="account.link_rejected", entity_type="telegram_account",
                entity_id=str(account["account_id"]), status="denied",
                metadata={"reason": "account_revoked"},
            )
            return {"status": "not_saved", "reason": "account is not active"}

        patient_id = account["patient_id"]
        previous = None
        if patient_id is None:
            cursor = c.execute(
                "INSERT INTO patients(name, phone, updated) VALUES(?,?,?) RETURNING id",
                (name, phone, now().isoformat(timespec="seconds")),
            )
            patient_id = cursor.fetchone()[0]
            linked = c.execute(
                """UPDATE patient_accounts SET patient_id=?, linked_at=?
                   WHERE id=? AND patient_id IS NULL AND status='active'""",
                (patient_id, now().isoformat(timespec="seconds"), account["account_id"]),
            )
            if linked.rowcount != 1:
                raise RuntimeError("Patient account changed during profile linking")
            record_event(
                c, actor_type="telegram", actor_id=telegram_user_id,
                action="account.linked", entity_type="telegram_account",
                entity_id=str(account["account_id"]),
                metadata={"patient_id": patient_id, "link_method": "self_registration"},
            )
        else:
            previous = c.execute(
                "SELECT name, phone FROM patients WHERE id=?",
                (patient_id,),
            ).fetchone()
            c.execute(
                "UPDATE patients SET name=?, phone=?, updated=? WHERE id=?",
                (name, phone, now().isoformat(timespec="seconds"), patient_id),
            )

        changed_fields = []
        if previous is None or previous[0] != name:
            changed_fields.append("name")
        if previous is None or previous[1] != phone:
            changed_fields.append("phone")
        if changed_fields:
            old_values = None
            if previous is not None:
                old_values = {
                    field: previous[0 if field == "name" else 1]
                    for field in changed_fields
                }
            new_values = {
                field: (name if field == "name" else phone)
                for field in changed_fields
            }
            record_event(
                c, actor_type="patient", actor_id=telegram_user_id,
                action="patient.profile_created" if previous is None else "patient.profile_updated",
                entity_type="patient", entity_id=str(patient_id),
                old_values=old_values, new_values=new_values,
                metadata={"changed_fields": changed_fields},
            )
    return {"status": "saved_profile", "name": name, "phone": phone}

def prepare_patient_profile_update(user_id, field):
    if field not in {"name", "phone"}:
        return {"status": "not_done", "reason": "profile field must be name or phone"}
    if get_patient(user_id).get("status") != "found":
        return {"status": "no_profile"}
    with _conn() as c:
        c.execute(
            "INSERT INTO pending_profile_updates(user_id, field, created) VALUES(?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET field=excluded.field, created=excluded.created",
            (str(user_id), field, now().isoformat(timespec="seconds")),
        )
        record_event(c, actor_type="patient", actor_id=str(user_id),
                     action="patient.profile_update_requested", entity_type="patient",
                     entity_id=str(user_id), status="pending", metadata={"field": field})
    return {"status": "awaiting_value", "field": field, "expires_in_seconds": 600}


def _pending_profile_field(user_id):
    with _conn() as c:
        row = c.execute("SELECT field, created FROM pending_profile_updates WHERE user_id=?",
                        (str(user_id),)).fetchone()
        if not row:
            return None
        if now() - datetime.fromisoformat(row[1]) >= timedelta(minutes=10):
            c.execute("DELETE FROM pending_profile_updates WHERE user_id=?", (str(user_id),))
            record_event(c, actor_type="system", actor_id="profile_update_expiry",
                         action="patient.profile_update_expired", entity_type="patient",
                         entity_id=str(user_id), status="expired", metadata={"field": row[0]})
            return None
        return row[0]


def clear_pending_profile_update(user_id):
    with _conn() as c:
        c.execute("DELETE FROM pending_profile_updates WHERE user_id=?", (str(user_id),))


def update_patient_name(user_id, name):
    name = str(name or "").strip()
    if not name:
        return {"status": "not_requested", "reason": "ask the patient which profile field they want to update first"}
    if len(name) < 2 or len(name) > 100 or any(ord(ch) < 32 for ch in name):
        return {"status": "not_saved", "reason": "name must be 2 to 100 characters on one line"}
    profile = get_patient(user_id)
    if profile.get("status") != "found":
        return {"status": "no_profile"}
    result = set_patient(user_id, name, profile["phone"])
    if result.get("status") == "saved_profile":
        clear_pending_profile_update(user_id)
    return result

def update_patient_phone(user_id, phone):
    phone = str(phone or "").strip()
    if not phone:
        return {"status": "not_requested", "reason": "ask the patient which profile field they want to update first"}
    digits = sum(ch.isdigit() for ch in phone)
    allowed = set("+0123456789 ()-.")
    if digits < 7 or digits > 15 or any(ch not in allowed and not ch.isdigit() for ch in phone):
        return {"status": "not_saved", "reason": "phone must contain 7 to 15 digits and only common phone punctuation"}
    profile = get_patient(user_id)
    if profile.get("status") != "found":
        return {"status": "no_profile"}
    result = set_patient(user_id, profile["name"], phone)
    if result.get("status") == "saved_profile":
        clear_pending_profile_update(user_id)
    return result


def my_appointments(user_id, include_history=False):
    """Return bookings owned by this active Telegram account only."""
    prof = get_patient(user_id)
    if prof.get("status") != "found":
        return {"status": "no_profile", "note": "No saved profile, so no bookings can be looked up. Ask for name and phone."}
    with _conn() as c:
        account_id = _active_account_id(c, user_id)
        if account_id is None:
            return {"status": "no_profile"}
        rows = c.execute(
            "SELECT id, day, slot FROM bookings WHERE account_id=? ORDER BY day, slot",
            (account_id,),
        ).fetchall()
    t_now = now()
    upcoming, recent, older = [], [], []
    for r in rows:
        item = {"appointment_id": r[0], "date": r[1], "time": r[2]}
        when = datetime.strptime(f"{r[1]} {r[2]}", "%Y-%m-%d %H:%M")
        if when >= t_now:
            upcoming.append(item)
        elif t_now - when < timedelta(hours=24):
            recent.append(item)
        else:
            older.append(item)
    out = {"status": "ok", "name": prof["name"], "upcoming": upcoming}
    if not upcoming and recent:
        out["recent_past"] = recent
        out["note"] = "No upcoming bookings. Say the patient HAD the booking(s) in recent_past (already passed) and offer a new one."
    if not upcoming and not recent:
        out["note"] = "No upcoming or recent bookings. Do not mention older ones unless the patient asks about past bookings."
    if include_history:
        out["history"] = older[-10:]
    return out

def _my_upcoming_booking(user_id, appointment_id):
    """Return (row, error), enforcing account ownership in the database query."""
    try:
        appointment_id = int(appointment_id)
    except (TypeError, ValueError):
        return None, {"status": "not_done", "reason": "appointment_id must be a number from get_my_appointments"}
    with _conn() as c:
        account_id = _active_account_id(c, user_id)
        if account_id is None:
            return None, {"status": "not_done", "reason": "no active patient account"}
        row = c.execute(
            """SELECT id, name, phone, day, slot, account_id
               FROM bookings WHERE id=? AND account_id=?""",
            (appointment_id, account_id),
        ).fetchone()
        if row is None:
            exists = c.execute("SELECT id FROM bookings WHERE id=?", (appointment_id,)).fetchone()
            if exists:
                record_event(
                    c, actor_type="telegram", actor_id=str(user_id),
                    action="patient.access_denied", entity_type="appointment",
                    entity_id=str(appointment_id), status="denied",
                    metadata={"operation": "view_or_change"},
                )
            return None, {"status": "not_done", "reason": "no such booking for this patient"}
    if datetime.strptime(f"{row[3]} {row[4]}", "%Y-%m-%d %H:%M") < now():
        return None, {"status": "not_done", "reason": "that booking has already passed"}
    return row, None

def prepare_cancel_appointment(user_id, appointment_id):
    row, err = _my_upcoming_booking(user_id, appointment_id)
    if err:
        return err
    return _save_pending_action(user_id, "cancel", {
        "appointment_id": row[0], "date": row[3], "time": row[4]
    })


def prepare_move_appointment(user_id, appointment_id, new_date, new_time):
    row, err = _my_upcoming_booking(user_id, appointment_id)
    if err:
        return err
    free = check_free_slots(new_date)
    if free["status"] != "ok":
        return {"status": "not_done", "reason": free.get("message", "invalid date")}
    slot = str(new_time or "").strip()
    if slot not in free["free_slots"]:
        return {"status": "not_done", "reason": "that time is not free",
                "free_slots": free["free_slots"], "free_summary": free.get("free_summary", "")}
    return _save_pending_action(user_id, "move", {
        "appointment_id": row[0], "old_date": row[3], "old_time": row[4],
        "new_date": free["date"], "new_time": slot,
    })


def _save_pending_action(user_id, action, details):
    with _conn() as c:
        existing = c.execute(
            "SELECT action, details, created FROM pending_appointment_actions WHERE user_id=?",
            (str(user_id),),
        ).fetchone()
        if existing and (now() - datetime.fromisoformat(existing[2])) < timedelta(minutes=5):
            return {"status": "pending_exists", "action": existing[0], "details": existing[1]}
        c.execute(
            "INSERT INTO pending_appointment_actions(user_id, action, details, created) VALUES(?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET action=excluded.action, details=excluded.details, created=excluded.created",
            (str(user_id), action, json.dumps(details), now().isoformat(timespec="seconds")),
        )
        safe_details = {k: v for k, v in details.items()
                        if k in {"appointment_id", "date", "time", "old_date", "old_time", "new_date", "new_time"}}
        record_event(c, actor_type="patient", actor_id=str(user_id),
                     action="appointment_action.prepared", entity_type="appointment_action",
                     entity_id=str(user_id), status="pending",
                     metadata={"action": action, "details": safe_details, "expires_in_seconds": 300})
    return {"status": "confirmation_required", "action": action, **details,
            "expires_in_seconds": 300}


def get_pending_action(user_id):
    with _conn() as c:
        row = c.execute(
            "SELECT action, details, created FROM pending_appointment_actions WHERE user_id=? FOR UPDATE",
            (str(user_id),),
        ).fetchone()
        if not row:
            return None
        created = datetime.fromisoformat(row[2])
        if now() - created >= timedelta(minutes=5):
            c.execute("DELETE FROM pending_appointment_actions WHERE user_id=?", (str(user_id),))
            record_event(c, actor_type="system", actor_id="appointment_action_expiry",
                         action="appointment_action.expired", entity_type="appointment_action",
                         entity_id=str(user_id), status="expired", metadata={"action": row[0]})
            return None
    return {"action": row[0], "details": json.loads(row[1]), "created": row[2]}


def clear_pending_action(user_id, reason="cleared"):
    with _conn() as c:
        row = c.execute("SELECT action FROM pending_appointment_actions WHERE user_id=?", (str(user_id),)).fetchone()
        deleted = c.execute("DELETE FROM pending_appointment_actions WHERE user_id=?", (str(user_id),)).rowcount
        if deleted and row:
            record_event(c, actor_type="patient", actor_id=str(user_id),
                         action="appointment_action.declined" if reason == "patient_declined" else "appointment_action.cleared",
                         entity_type="appointment_action", entity_id=str(user_id),
                         status="cancelled", metadata={"action": row[0], "reason": reason})


def confirm_pending_action(user_id):
    """Apply a confirmed action while holding its pending-row lock.

    The pending row is deleted only after the operation returns. If the process
    dies after a booking/cancellation/move commits but before this transaction
    commits, a later confirmation detects the already-applied result and does
    not repeat the side effect.
    """
    with _conn() as pending_connection:
        pending = pending_connection.execute(
            "SELECT action, details, created FROM pending_appointment_actions WHERE user_id=? FOR UPDATE",
            (str(user_id),),
        ).fetchone()
        if not pending:
            return {"status": "no_pending_action"}

        action, raw_details, created_text = pending
        details = json.loads(raw_details)
        created = datetime.fromisoformat(created_text)
        if now() - created >= timedelta(minutes=5):
            pending_connection.execute(
                "DELETE FROM pending_appointment_actions WHERE user_id=?", (str(user_id),)
            )
            record_event(
                pending_connection, actor_type="patient", actor_id=str(user_id),
                action="appointment_action.expired", entity_type="appointment_action",
                entity_id=str(user_id), status="expired", metadata={"action": action},
            )
            return {"status": "expired"}

        result = None
        if action == "cancel":
            row, error = _my_upcoming_booking(user_id, details["appointment_id"])
            if error:
                # Recover a cancellation that committed just before a process crash.
                account_id = _active_account_id(pending_connection, user_id)
                existing = None
                if account_id is not None:
                    existing = pending_connection.execute(
                        "SELECT id FROM bookings WHERE id=? AND account_id=?",
                        (details["appointment_id"], account_id),
                    ).fetchone()
                if existing is None and account_id is not None:
                    result = {
                        "status": "cancelled",
                        "appointment_id": details["appointment_id"],
                        "date": details["date"],
                        "time": details["time"],
                    }
                else:
                    result = error
            else:
                with _conn() as operation_connection:
                    deleted = operation_connection.execute(
                        "DELETE FROM bookings WHERE id=? AND account_id=?",
                        (row[0], row[5]),
                    )
                    if deleted.rowcount:
                        record_event(
                            operation_connection, actor_type="patient", actor_id=str(user_id),
                            action="appointment.cancelled", entity_type="appointment",
                            entity_id=str(row[0]), old_values={"date": row[3], "time": row[4]},
                        )
                result = {
                    "status": "cancelled", "appointment_id": row[0],
                    "date": row[3], "time": row[4],
                }

        elif action == "move":
            account_id = _active_account_id(pending_connection, user_id)
            current = None
            if account_id is not None:
                current = pending_connection.execute(
                    "SELECT id, day, slot FROM bookings WHERE id=? AND account_id=?",
                    (details["appointment_id"], account_id),
                ).fetchone()
            if current and current[1] == details["new_date"] and current[2] == details["new_time"]:
                # Recover a move that committed before a crash, even if its new
                # appointment time has since passed.
                result = {
                    "status": "moved", "appointment_id": current[0],
                    "old": {"date": details["old_date"], "time": details["old_time"]},
                    "new": {"date": current[1], "time": current[2]},
                }
            else:
                row, error = _my_upcoming_booking(user_id, details["appointment_id"])
                if error:
                    result = error
                else:
                    free = check_free_slots(details["new_date"])
                    if free["status"] != "ok" or details["new_time"] not in free["free_slots"]:
                        result = {
                            "status": "not_done",
                            "reason": "the requested time is no longer available",
                            "free_slots": free.get("free_slots", []),
                        }
                    else:
                        try:
                            with _conn() as operation_connection:
                                updated = operation_connection.execute(
                                    "UPDATE bookings SET day=?, slot=?, created=? WHERE id=? AND account_id=?",
                                    (free["date"], details["new_time"],
                                     now().isoformat(timespec="seconds"), row[0], row[5]),
                                )
                                if updated.rowcount:
                                    record_event(
                                        operation_connection, actor_type="patient", actor_id=str(user_id),
                                        action="appointment.moved", entity_type="appointment",
                                        entity_id=str(row[0]),
                                        old_values={"date": row[3], "time": row[4]},
                                        new_values={"date": free["date"], "time": details["new_time"]},
                                    )
                            if not updated.rowcount:
                                result = {
                                    "status": "not_done",
                                    "reason": "the booking changed before it could be moved",
                                }
                            else:
                                result = {
                                    "status": "moved", "appointment_id": row[0],
                                    "old": {"date": row[3], "time": row[4]},
                                    "new": {"date": free["date"], "time": details["new_time"]},
                                }
                        except psycopg.errors.UniqueViolation:
                            result = {"status": "not_done", "reason": "that time was just taken"}

        elif action == "book":
            account_id = _active_account_id(pending_connection, user_id)
            existing = None
            if account_id is not None:
                existing = pending_connection.execute(
                    """SELECT id FROM bookings
                       WHERE account_id=? AND day=? AND slot=? AND name=? AND phone=?""",
                    (account_id, details["date"], details["time"],
                     details["name"], details["phone"]),
                ).fetchone()
            if existing:
                # Recover a booking that committed before the process stopped.
                result = {
                    "status": "saved", "appointment_id": existing[0],
                    "name": details["name"], "phone": details["phone"],
                    "date": details["date"], "time": details["time"],
                }
            else:
                result = save_appointment(
                    details["name"], details["phone"], details["date"], details["time"],
                    user_id=user_id,
                )
        else:
            result = {"status": "not_done", "reason": "unknown pending action"}

        pending_connection.execute(
            "DELETE FROM pending_appointment_actions WHERE user_id=?", (str(user_id),)
        )
        return result


def create_handoff(user_id, reason, last_message="", urgent=False):
    """Ask a human to take over. The bot sends the staff notification (see bot.py)."""
    prof = get_patient(user_id)
    name = prof.get("name") if prof.get("status") == "found" else None
    phone = prof.get("phone") if prof.get("status") == "found" else None
    with _conn() as c:
        # Serialize the deduplication check for this patient across bot workers.
        c.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))",
                  ("handoff:" + str(user_id),))
        # do not alert staff twice for the same patient within 10 minutes
        recent = c.execute(
            "SELECT id, created, notified, urgent FROM handoffs WHERE user_id=? ORDER BY id DESC LIMIT 1", (str(user_id),)
        ).fetchone()
        if recent and (now() - datetime.fromisoformat(recent[1])) < timedelta(minutes=10):
            if urgent and not recent[3]:
                c.execute(
                    "UPDATE handoffs SET urgent=TRUE, reason=?, last_message=?, notified=FALSE WHERE id=?",
                    (str(reason)[:300], str(last_message)[:500], recent[0]),
                )
                record_event(c, actor_type="patient", actor_id=str(user_id),
                             action="handoff.escalated", entity_type="handoff",
                             entity_id=str(recent[0]), metadata={"urgent": True})
            return {"status": "queued" if urgent and not recent[3] else
                    ("already_sent" if recent[2] else "queued"),
                    "handoff_id": recent[0], "clinic_phone": os.getenv("CLINIC_PHONE", "").strip(),
                    "profile_known": bool(name)}
        cursor = c.execute(
            "INSERT INTO handoffs (user_id,name,phone,reason,last_message,urgent,created) "
            "VALUES (?,?,?,?,?,?,?) RETURNING id",
            (str(user_id), name, phone, str(reason)[:300], str(last_message)[:500], bool(urgent),
             now().isoformat(timespec="seconds")),
        )
        handoff_id = cursor.fetchone()[0]
        record_event(c, actor_type="patient", actor_id=str(user_id),
                     action="handoff.created", entity_type="handoff", entity_id=str(handoff_id),
                     status="queued", metadata={"urgent": bool(urgent), "profile_known": bool(name)})
    return {"status": "queued", "handoff_id": handoff_id,
            "clinic_phone": os.getenv("CLINIC_PHONE", "").strip(), "profile_known": bool(name)}


def due_reminders():
    """Bookings that start within REMINDER_HOURS (default 24) and have not been reminded.
    A booking made INSIDE that window is not reminded (the patient just booked it).
    Each item uses the Telegram user_id stored on the booking."""
    if os.getenv("REMINDERS_ENABLED", "1").strip().lower() in ("0", "off", "no", "false"):
        return []
    try:
        hours = float(os.getenv("REMINDER_HOURS", "24"))
    except ValueError:
        hours = 24.0
    t_now = now()
    out = []
    with _conn() as c:
        rows = c.execute("""SELECT b.id, b.name, b.phone, b.day, b.slot, b.created, pa.telegram_user_id
                            FROM bookings b JOIN patient_accounts pa ON pa.id=b.account_id
                            WHERE pa.status='active'""").fetchall()
        sent = {(r[0], r[1], r[2]) for r in c.execute("SELECT booking_id, day, slot FROM reminders_sent")}
    for bid, name, phone, day, slot, created, user_id in rows:
        if user_id is None:
            continue
        if (bid, day, slot) in sent:
            continue
        when = datetime.strptime(f"{day} {slot}", "%Y-%m-%d %H:%M")
        if not (timedelta(0) < when - t_now <= timedelta(hours=hours)):
            continue
        try:
            made = datetime.fromisoformat(created)
        except (TypeError, ValueError):
            made = None
        if made and when - made <= timedelta(hours=hours):
            continue  # booked inside the window: no reminder needed
        out.append({"booking_id": bid, "user_id": user_id, "name": name, "day": day, "slot": slot})
    return out


def mark_reminder_sent(booking_id, day, slot):
    with _conn() as c:
        cur = c.execute("INSERT INTO reminders_sent(booking_id,day,slot,sent) VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
                        (booking_id, day, slot, now().isoformat(timespec="seconds")))
        if cur.rowcount:
            row = c.execute("SELECT account_id FROM bookings WHERE id=?", (booking_id,)).fetchone()
            record_event(c, actor_type="system", actor_id="reminder_loop",
                         action="reminder.sent", entity_type="appointment", entity_id=str(booking_id),
                         metadata={"date": day, "time": slot,
                                   "account_id": row[0] if row and row[0] is not None else None})


def pending_handoffs():
    with _conn() as c:
        rows = c.execute(
            "SELECT id,user_id,name,phone,reason,last_message,urgent,created FROM handoffs WHERE notified=FALSE ORDER BY id"
        ).fetchall()
    return [dict(zip(("id", "user_id", "name", "phone", "reason", "last_message", "urgent", "created"), r)) for r in rows]


def mark_handoff_notified(handoff_id):
    with _conn() as c:
        row = c.execute("SELECT user_id FROM handoffs WHERE id=?", (handoff_id,)).fetchone()
        cur = c.execute("UPDATE handoffs SET notified=TRUE WHERE id=?", (handoff_id,))
        if cur.rowcount and row:
            record_event(c, actor_type="system", actor_id="staff_notification",
                         action="handoff.notified", entity_type="handoff", entity_id=str(handoff_id),
                         metadata={"patient_id": str(row[0])})


def _parse_day(day):
    try:
        d = datetime.strptime(str(day).strip(), "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("date must look like 2026-11-14")
    return d


def _all_slots():
    open_h, close_h, slot, _ = _settings()
    t = datetime(2000, 1, 1, open_h)
    end = datetime(2000, 1, 1, close_h) if close_h < 24 else datetime(2000, 1, 2)
    out = []
    while t + timedelta(minutes=slot) <= end:
        out.append(t.strftime("%H:%M"))
        t += timedelta(minutes=slot)
    return out


def _ranges(slots):
    """['10:00','10:30','11:00','12:00'] -> '10:00-11:00, 12:00' (short, readable)."""
    if not slots:
        return ""
    step = _settings()[2]
    mins = [int(s[:2]) * 60 + int(s[3:]) for s in slots]
    groups, start, prev = [], mins[0], mins[0]
    for m in mins[1:] + [None]:
        if m is not None and m - prev == step:
            prev = m
            continue
        f = lambda x: f"{x // 60:02d}:{x % 60:02d}"
        groups.append(f(start) if start == prev else f"{f(start)}-{f(prev)}")
        if m is not None:
            start = prev = m
    return ", ".join(groups)


def check_free_slots(day, around=None):
    """Free appointment times for one day (YYYY-MM-DD). If `around` (HH:MM) is given,
    also return the free slots sorted by distance from that time, so the AI never
    has to do time arithmetic itself."""
    try:
        d = _parse_day(day)
    except ValueError as e:
        return {"status": "error", "message": str(e)}
    if d < now().date():
        return {"status": "error", "message": "that date is in the past"}
    if d.weekday() in _settings()[3]:
        return {"status": "closed", "message": f"The clinic is closed on {d.strftime('%A')}s."}
    with _conn() as c:
        taken = {r[0] for r in c.execute("SELECT slot FROM bookings WHERE day=?", (d.isoformat(),))}
    free = [s for s in _all_slots() if s not in taken]
    if d == now().date():
        t_now = now().strftime("%H:%M")
        free = [s for s in free if s > t_now]
    out = {"status": "ok", "date": d.isoformat(), "free_slots": free,
           "free_summary": _ranges(free)}
    if around:
        try:
            h, m = str(around).strip().split(":")
            target = int(h) * 60 + int(m)
            out["requested_time"] = f"{int(h):02d}:{int(m):02d}"
            out["requested_time_is_free"] = out["requested_time"] in free
            out["closest_free_slots"] = sorted(
                free, key=lambda s: abs(int(s[:2]) * 60 + int(s[3:]) - target)
            )[:3]
        except ValueError:
            pass
    return out


def save_appointment(name, phone, day, time, user_id):
    """Save a booking for the active Telegram account. Never double-books."""
    try:
        account = ensure_telegram_account(user_id)
    except Exception:
        return {"status": "not_saved", "reason": "patient account could not be verified"}
    if account["status"] != "active":
        return {"status": "not_saved", "reason": "Telegram account is not active"}
    account_id = account["account_id"]
    missing = [k for k, v in (("name", name), ("phone", phone), ("date", day), ("time", time))
               if not isinstance(v, str) or not v.strip()]
    if missing:
        return {"status": "not_saved", "missing": missing,
                "instruction": "Ask the patient for the missing details, then try again."}
    free = check_free_slots(day)
    if free["status"] != "ok":
        return {"status": "not_saved", "reason": free.get("message", "invalid date")}
    slot = time.strip()
    if slot not in _all_slots():
        return {"status": "not_saved", "reason": "time must be a slot like 14:30",
                "free_slots": free["free_slots"]}
    if slot not in free["free_slots"]:
        return {"status": "not_saved", "reason": "that time is already taken",
                "free_slots": free["free_slots"]}
    try:
        with _conn() as c:
            # Lock the account row so revocation and booking have a clear order:
            # a booking either commits before revocation, or observes the revoked state.
            active_account = c.execute(
                "SELECT id FROM patient_accounts WHERE id=? AND status='active' FOR UPDATE",
                (account_id,),
            ).fetchone()
            if active_account is None:
                return {"status": "not_saved", "reason": "Telegram account is not active"}
            cur = c.execute(
                """INSERT INTO bookings (name, phone, day, slot, created, user_id, account_id)
                   VALUES (?,?,?,?,?,?,?) RETURNING id""",
                (name.strip(), phone.strip(), free["date"], slot,
                 now().isoformat(timespec="seconds"), str(user_id), account_id),
            )
            booking_id = cur.fetchone()[0]
            record_event(c, actor_type="patient", actor_id=str(user_id),
                         action="appointment.booked", entity_type="appointment",
                         entity_id=str(booking_id), new_values={"date": free["date"], "time": slot})
    except psycopg.errors.UniqueViolation:   # PostgreSQL rejected a concurrent slot conflict
        try:
            log_event(actor_type="patient", actor_id=str(user_id),
                      action="appointment.booking_failed", entity_type="appointment",
                      status="failed", metadata={"date": free["date"], "time": slot, "reason": "slot_conflict"})
        except Exception:
            pass
        return {"status": "not_saved", "reason": "that time was just taken",
                "free_slots": check_free_slots(day).get("free_slots", [])}
    return {"status": "saved", "appointment_id": booking_id, "name": name.strip(),
            "phone": phone.strip(), "date": free["date"], "time": slot}


def prepare_save_appointment(user_id, name, phone, day, time):
    missing = [k for k, v in (("name", name), ("phone", phone), ("date", day), ("time", time))
               if not isinstance(v, str) or not v.strip()]
    if missing:
        return {"status": "not_saved", "missing": missing}
    free = check_free_slots(day)
    if free["status"] != "ok":
        return {"status": "not_saved", "reason": free.get("message", "invalid date")}
    slot = time.strip()
    if slot not in free["free_slots"]:
        return {"status": "not_saved", "reason": "that time is no longer free",
                "free_slots": free["free_slots"]}
    return _save_pending_action(user_id, "book", {
        "name": name.strip(), "phone": phone.strip(), "date": free["date"], "time": slot,
    })
