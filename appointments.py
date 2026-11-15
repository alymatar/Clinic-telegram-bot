import os
import json
import sqlite3
from dotenv import load_dotenv
from datetime import datetime, date as date_cls, timedelta
from pathlib import Path
from audit import ensure_schema, record_event, log_event

load_dotenv(override=True)
DB = Path(__file__).with_name("clinic.sqlite3")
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
    c = sqlite3.connect(DB)
    c.execute("""CREATE TABLE IF NOT EXISTS bookings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL, phone TEXT NOT NULL,
        day TEXT NOT NULL, slot TEXT NOT NULL, created TEXT NOT NULL, user_id TEXT,
        UNIQUE(day, slot))""")   # the database itself refuses two bookings at the same time
    c.execute("""CREATE TABLE IF NOT EXISTS reminders_sent (
        booking_id INTEGER NOT NULL, day TEXT NOT NULL, slot TEXT NOT NULL,
        sent TEXT NOT NULL, PRIMARY KEY (booking_id, day, slot))""")
    c.execute("""CREATE TABLE IF NOT EXISTS handoffs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL, name TEXT, phone TEXT,
        reason TEXT NOT NULL, last_message TEXT, urgent INTEGER NOT NULL DEFAULT 0,
        created TEXT NOT NULL, notified INTEGER NOT NULL DEFAULT 0)""")
    c.execute("""CREATE TABLE IF NOT EXISTS patients (
        user_id TEXT PRIMARY KEY, name TEXT NOT NULL, phone TEXT NOT NULL, updated TEXT NOT NULL)""")
    booking_columns = {row[1] for row in c.execute("PRAGMA table_info(bookings)")}
    if "user_id" not in booking_columns:
        c.execute("ALTER TABLE bookings ADD COLUMN user_id TEXT")
    # Link legacy bookings only when the complete phone number identifies one profile.
    # Ambiguous records remain unlinked instead of being exposed to the wrong patient.
    profiles = c.execute("SELECT user_id, phone FROM patients").fetchall()
    profiles_by_phone = {}
    for uid, phone in profiles:
        digits = "".join(ch for ch in (phone or "") if ch.isdigit())
        profiles_by_phone.setdefault(digits, []).append(uid)
    legacy = c.execute("SELECT id, phone FROM bookings WHERE user_id IS NULL").fetchall()
    for booking_id, phone in legacy:
        digits = "".join(ch for ch in (phone or "") if ch.isdigit())
        matches = profiles_by_phone.get(digits, [])
        if digits and len(matches) == 1:
            c.execute("UPDATE bookings SET user_id=? WHERE id=?", (str(matches[0]), booking_id))
    c.execute("""CREATE TABLE IF NOT EXISTS pending_appointment_actions (
        user_id TEXT PRIMARY KEY, action TEXT NOT NULL, details TEXT NOT NULL,
        created TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS pending_profile_updates (
        user_id TEXT PRIMARY KEY, field TEXT NOT NULL, created TEXT NOT NULL)""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_bookings_user_day ON bookings(user_id, day, slot)")
    ensure_schema(c)
    return c


def get_patient(user_id):
    """The saved name and phone of this chat's patient (or none)."""
    with _conn() as c:
        row = c.execute("SELECT name, phone FROM patients WHERE user_id=?", (str(user_id),)).fetchone()
    if not row:
        return {"status": "none", "note": "No saved profile yet. Ask the patient for full name and phone."}
    return {"status": "found", "name": row[0], "phone": row[1]}


def set_patient(user_id, name, phone):
    name = str(name or "").strip()
    phone = str(phone or "").strip()
    phone_digits = sum(ch.isdigit() for ch in phone)
    if len(name) < 2 or len(name) > 100 or phone_digits < 7 or phone_digits > 15:
        return {"status": "not_saved", "reason": "need a name of 2 to 100 characters and a phone with 7 to 15 digits"}
    with _conn() as c:
        previous = c.execute("SELECT name, phone FROM patients WHERE user_id=?", (str(user_id),)).fetchone()
        c.execute(
            "INSERT INTO patients(user_id,name,phone,updated) VALUES(?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET name=excluded.name, phone=excluded.phone, updated=excluded.updated",
            (str(user_id), name, phone, now().isoformat(timespec="seconds")),
        )
        changed_fields = []
        if previous is None or previous[0] != name: changed_fields.append("name")
        if previous is None or previous[1] != phone: changed_fields.append("phone")
        if changed_fields:
            # Profile audit events intentionally retain the actual before/after values.
            # Keep this PII limited to this specific event; never copy it into AI/tool metadata.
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
            record_event(c, actor_type="patient", actor_id=str(user_id),
                         action="patient.profile_created" if previous is None else "patient.profile_updated",
                         entity_type="patient", entity_id=str(user_id),
                         old_values=old_values, new_values=new_values,
                         metadata={"changed_fields": changed_fields})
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
    """This patient's bookings, sorted by the clinic's current time:
    - upcoming: bookings that have not started yet (always returned)
    - recent_past: started less than 24 hours ago (returned ONLY if there is nothing upcoming)
    - history: older bookings (returned ONLY when include_history is true)"""
    prof = get_patient(user_id)
    if prof.get("status") != "found":
        return {"status": "no_profile", "note": "No saved profile, so no bookings can be looked up. Ask for name and phone."}
    with _conn() as c:
        rows = c.execute("SELECT id, day, slot FROM bookings WHERE user_id=? ORDER BY day, slot",
                         (str(user_id),)).fetchall()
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
    """Return (row, error). Only this patient's own, not-yet-started booking."""
    prof = get_patient(user_id)
    if prof.get("status") != "found":
        return None, {"status": "not_done", "reason": "no saved profile; ask the patient for name and phone first"}
    try:
        appointment_id = int(appointment_id)
    except (TypeError, ValueError):
        return None, {"status": "not_done", "reason": "appointment_id must be a number from get_my_appointments"}
    with _conn() as c:
        row = c.execute("SELECT id, name, phone, day, slot, user_id FROM bookings WHERE id=?", (appointment_id,)).fetchone()
    if not row or row[5] != str(user_id):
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
            "SELECT action, details, created FROM pending_appointment_actions WHERE user_id=?",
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
    # Claim the pending action atomically so two near-simultaneous YES messages
    # cannot both execute it.
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT action, details, created FROM pending_appointment_actions WHERE user_id=?",
            (str(user_id),),
        ).fetchone()
        if not row:
            return {"status": "no_pending_action"}
        created = datetime.fromisoformat(row[2])
        c.execute("DELETE FROM pending_appointment_actions WHERE user_id=?", (str(user_id),))
        if now() - created >= timedelta(minutes=5):
            record_event(c, actor_type="patient", actor_id=str(user_id),
                         action="appointment_action.expired", entity_type="appointment_action",
                         entity_id=str(user_id), status="expired", metadata={"action": row[0]})
            return {"status": "expired"}
    action, details = row[0], json.loads(row[1])
    if action == "cancel":
        row, err = _my_upcoming_booking(user_id, details["appointment_id"])
        if err:
            return err
        with _conn() as c:
            c.execute("DELETE FROM bookings WHERE id=?", (row[0],))
            record_event(c, actor_type="patient", actor_id=str(user_id),
                         action="appointment.cancelled", entity_type="appointment",
                         entity_id=str(row[0]), old_values={"date": row[3], "time": row[4]})
        return {"status": "cancelled", "appointment_id": row[0], "date": row[3], "time": row[4]}
    if action == "move":
        row, err = _my_upcoming_booking(user_id, details["appointment_id"])
        if err:
            return err
        free = check_free_slots(details["new_date"])
        if free["status"] != "ok" or details["new_time"] not in free["free_slots"]:
            return {"status": "not_done", "reason": "the requested time is no longer available",
                    "free_slots": free.get("free_slots", [])}
        try:
            with _conn() as c:
                c.execute("UPDATE bookings SET day=?, slot=?, created=? WHERE id=?",
                          (free["date"], details["new_time"], now().isoformat(timespec="seconds"), row[0]))
                record_event(c, actor_type="patient", actor_id=str(user_id),
                             action="appointment.moved", entity_type="appointment", entity_id=str(row[0]),
                             old_values={"date": row[3], "time": row[4]},
                             new_values={"date": free["date"], "time": details["new_time"]})
        except sqlite3.IntegrityError:
            return {"status": "not_done", "reason": "that time was just taken"}
        return {"status": "moved", "appointment_id": row[0],
                "old": {"date": row[3], "time": row[4]},
                "new": {"date": free["date"], "time": details["new_time"]}}
    if action == "book":
        return save_appointment(details["name"], details["phone"], details["date"], details["time"], user_id=user_id)
    return {"status": "not_done", "reason": "unknown pending action"}


def create_handoff(user_id, reason, last_message="", urgent=False):
    """Ask a human to take over. The bot sends the staff notification (see bot.py)."""
    prof = get_patient(user_id)
    name = prof.get("name") if prof.get("status") == "found" else None
    phone = prof.get("phone") if prof.get("status") == "found" else None
    with _conn() as c:
        # do not alert staff twice for the same patient within 10 minutes
        recent = c.execute(
            "SELECT id, created, notified, urgent FROM handoffs WHERE user_id=? ORDER BY id DESC LIMIT 1", (str(user_id),)
        ).fetchone()
        if recent and (now() - datetime.fromisoformat(recent[1])) < timedelta(minutes=10):
            if urgent and not recent[3]:
                c.execute("UPDATE handoffs SET urgent=1, reason=?, last_message=? WHERE id=?",
                          (str(reason)[:300], str(last_message)[:500], recent[0]))
                record_event(c, actor_type="patient", actor_id=str(user_id),
                             action="handoff.escalated", entity_type="handoff",
                             entity_id=str(recent[0]), metadata={"urgent": True})
            return {"status": "already_sent" if recent[2] else "queued",
                    "handoff_id": recent[0], "clinic_phone": os.getenv("CLINIC_PHONE", "").strip(),
                    "profile_known": bool(name)}
        cursor = c.execute(
            "INSERT INTO handoffs (user_id,name,phone,reason,last_message,urgent,created) VALUES (?,?,?,?,?,?,?)",
            (str(user_id), name, phone, str(reason)[:300], str(last_message)[:500], 1 if urgent else 0,
             now().isoformat(timespec="seconds")),
        )
        record_event(c, actor_type="patient", actor_id=str(user_id),
                     action="handoff.created", entity_type="handoff", entity_id=str(cursor.lastrowid),
                     status="queued", metadata={"urgent": bool(urgent), "profile_known": bool(name)})
    return {"status": "queued", "handoff_id": cursor.lastrowid,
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
        rows = c.execute("SELECT id, name, phone, day, slot, created, user_id FROM bookings").fetchall()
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
        cur = c.execute("INSERT OR IGNORE INTO reminders_sent(booking_id,day,slot,sent) VALUES(?,?,?,?)",
                        (booking_id, day, slot, now().isoformat(timespec="seconds")))
        if cur.rowcount:
            row = c.execute("SELECT user_id FROM bookings WHERE id=?", (booking_id,)).fetchone()
            record_event(c, actor_type="system", actor_id="reminder_loop",
                         action="reminder.sent", entity_type="appointment", entity_id=str(booking_id),
                         metadata={"date": day, "time": slot,
                                   "patient_id": str(row[0]) if row and row[0] is not None else None})


def pending_handoffs():
    with _conn() as c:
        rows = c.execute(
            "SELECT id,user_id,name,phone,reason,last_message,urgent,created FROM handoffs WHERE notified=0 ORDER BY id"
        ).fetchall()
    return [dict(zip(("id", "user_id", "name", "phone", "reason", "last_message", "urgent", "created"), r)) for r in rows]


def mark_handoff_notified(handoff_id):
    with _conn() as c:
        row = c.execute("SELECT user_id FROM handoffs WHERE id=?", (handoff_id,)).fetchone()
        cur = c.execute("UPDATE handoffs SET notified=1 WHERE id=?", (handoff_id,))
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
    while t < end:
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
    """Save a booking if the slot is free. Never double-books."""
    if user_id is None or not str(user_id).strip():
        return {"status": "not_saved", "reason": "Telegram patient identity is required"}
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
            cur = c.execute(
                "INSERT INTO bookings (name, phone, day, slot, created, user_id) VALUES (?,?,?,?,?,?)",
                (name.strip(), phone.strip(), free["date"], slot,
                 now().isoformat(timespec="seconds"), str(user_id)))
            record_event(c, actor_type="patient", actor_id=str(user_id),
                         action="appointment.booked", entity_type="appointment",
                         entity_id=str(cur.lastrowid), new_values={"date": free["date"], "time": slot})
    except sqlite3.IntegrityError:   # someone booked the same slot a moment ago
        try:
            log_event(actor_type="patient", actor_id=str(user_id),
                      action="appointment.booking_failed", entity_type="appointment",
                      status="failed", metadata={"date": free["date"], "time": slot, "reason": "slot_conflict"})
        except Exception:
            pass
        return {"status": "not_saved", "reason": "that time was just taken",
                "free_slots": check_free_slots(day).get("free_slots", [])}
    return {"status": "saved", "appointment_id": cur.lastrowid, "name": name.strip(),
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
