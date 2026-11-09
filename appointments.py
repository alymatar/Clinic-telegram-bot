import os
import sqlite3
from dotenv import load_dotenv
from datetime import datetime, date as date_cls, timedelta
from pathlib import Path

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
        day TEXT NOT NULL, slot TEXT NOT NULL, created TEXT NOT NULL,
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
    if len(name) < 2 or sum(ch.isdigit() for ch in phone) < 7:
        return {"status": "not_saved", "reason": "need a full name and a phone number with at least 7 digits"}
    with _conn() as c:
        c.execute(
            "INSERT INTO patients(user_id,name,phone,updated) VALUES(?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET name=excluded.name, phone=excluded.phone, updated=excluded.updated",
            (str(user_id), name, phone, now().isoformat(timespec="seconds")),
        )
    c.close()
    return {"status": "saved_profile", "name": name, "phone": phone}


def my_appointments(user_id, include_history=False):
    """This patient's bookings, sorted by the clinic's current time:
    - upcoming: bookings that have not started yet (always returned)
    - recent_past: started less than 24 hours ago (returned ONLY if there is nothing upcoming)
    - history: older bookings (returned ONLY when include_history is true)"""
    prof = get_patient(user_id)
    if prof.get("status") != "found":
        return {"status": "no_profile", "note": "No saved profile, so no bookings can be looked up. Ask for name and phone."}
    digits = "".join(ch for ch in prof["phone"] if ch.isdigit())[-7:]
    with _conn() as c:
        rows = c.execute("SELECT id, day, slot, phone FROM bookings ORDER BY day, slot").fetchall()
    t_now = now()
    upcoming, recent, older = [], [], []
    for r in rows:
        if "".join(ch for ch in r[3] if ch.isdigit())[-7:] != digits:
            continue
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
    digits = "".join(ch for ch in prof["phone"] if ch.isdigit())[-7:]
    try:
        appointment_id = int(appointment_id)
    except (TypeError, ValueError):
        return None, {"status": "not_done", "reason": "appointment_id must be a number from get_my_appointments"}
    with _conn() as c:
        row = c.execute("SELECT id, name, phone, day, slot FROM bookings WHERE id=?", (appointment_id,)).fetchone()
    if not row or "".join(ch for ch in row[2] if ch.isdigit())[-7:] != digits:
        return None, {"status": "not_done", "reason": "no such booking for this patient"}
    if datetime.strptime(f"{row[3]} {row[4]}", "%Y-%m-%d %H:%M") < now():
        return None, {"status": "not_done", "reason": "that booking has already passed"}
    return row, None


def cancel_appointment(user_id, appointment_id):
    row, err = _my_upcoming_booking(user_id, appointment_id)
    if err:
        return err
    with _conn() as c:
        c.execute("DELETE FROM bookings WHERE id=?", (row[0],))
    return {"status": "cancelled", "appointment_id": row[0], "date": row[3], "time": row[4]}


def move_appointment(user_id, appointment_id, new_date, new_time):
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
    try:
        with _conn() as c:
            c.execute("UPDATE bookings SET day=?, slot=?, created=? WHERE id=?", (free["date"], slot, now().isoformat(timespec="seconds"), row[0]))
    except sqlite3.IntegrityError:
        return {"status": "not_done", "reason": "that time was just taken"}
    return {"status": "moved", "appointment_id": row[0], "old": {"date": row[3], "time": row[4]},
            "new": {"date": free["date"], "time": slot}}


def create_handoff(user_id, reason, last_message="", urgent=False):
    """Ask a human to take over. The bot sends the staff notification (see bot.py)."""
    prof = get_patient(user_id)
    name = prof.get("name") if prof.get("status") == "found" else None
    phone = prof.get("phone") if prof.get("status") == "found" else None
    with _conn() as c:
        # do not alert staff twice for the same patient within 10 minutes
        recent = c.execute(
            "SELECT created FROM handoffs WHERE user_id=? ORDER BY id DESC LIMIT 1", (str(user_id),)
        ).fetchone()
        if recent and (now() - datetime.fromisoformat(recent[0])) < timedelta(minutes=10):
            return {"status": "already_notified", "clinic_phone": os.getenv("CLINIC_PHONE", "").strip()}
        c.execute(
            "INSERT INTO handoffs (user_id,name,phone,reason,last_message,urgent,created) VALUES (?,?,?,?,?,?,?)",
            (str(user_id), name, phone, str(reason)[:300], str(last_message)[:500], 1 if urgent else 0,
             now().isoformat(timespec="seconds")),
        )
    return {"status": "staff_notified", "clinic_phone": os.getenv("CLINIC_PHONE", "").strip(),
            "profile_known": bool(name)}


def due_reminders():
    """Bookings that start within REMINDER_HOURS (default 24) and have not been reminded.
    A booking made INSIDE that window is not reminded (the patient just booked it).
    Each item includes the telegram user_id of the patient (matched by the last 7 phone digits)."""
    if os.getenv("REMINDERS_ENABLED", "1").strip().lower() in ("0", "off", "no", "false"):
        return []
    try:
        hours = float(os.getenv("REMINDER_HOURS", "24"))
    except ValueError:
        hours = 24.0
    t_now = now()
    out = []
    with _conn() as c:
        rows = c.execute("SELECT id, name, phone, day, slot, created FROM bookings").fetchall()
        sent = {(r[0], r[1], r[2]) for r in c.execute("SELECT booking_id, day, slot FROM reminders_sent")}
        pats = c.execute("SELECT user_id, phone FROM patients").fetchall()
    by_digits = {}
    for uid, ph in pats:
        by_digits[("".join(ch for ch in (ph or "") if ch.isdigit()))[-7:]] = uid
    for bid, name, phone, day, slot, created in rows:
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
        uid = by_digits.get(("".join(ch for ch in phone if ch.isdigit()))[-7:])
        if uid is None:
            continue
        out.append({"booking_id": bid, "user_id": uid, "name": name, "day": day, "slot": slot})
    return out


def mark_reminder_sent(booking_id, day, slot):
    with _conn() as c:
        c.execute("INSERT OR IGNORE INTO reminders_sent(booking_id,day,slot,sent) VALUES(?,?,?,?)",
                  (booking_id, day, slot, now().isoformat(timespec="seconds")))


def pending_handoffs():
    with _conn() as c:
        rows = c.execute(
            "SELECT id,user_id,name,phone,reason,last_message,urgent,created FROM handoffs WHERE notified=0 ORDER BY id"
        ).fetchall()
    return [dict(zip(("id", "user_id", "name", "phone", "reason", "last_message", "urgent", "created"), r)) for r in rows]


def mark_handoff_notified(handoff_id):
    with _conn() as c:
        c.execute("UPDATE handoffs SET notified=1 WHERE id=?", (handoff_id,))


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


def save_appointment(name, phone, day, time):
    """Save a booking if the slot is free. Never double-books."""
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
                "INSERT INTO bookings (name, phone, day, slot, created) VALUES (?,?,?,?,?)",
                (name.strip(), phone.strip(), free["date"], slot,
                 now().isoformat(timespec="seconds")))
    except sqlite3.IntegrityError:   # someone booked the same slot a moment ago
        return {"status": "not_saved", "reason": "that time was just taken",
                "free_slots": check_free_slots(day).get("free_slots", [])}
    return {"status": "saved", "appointment_id": cur.lastrowid, "name": name.strip(),
            "phone": phone.strip(), "date": free["date"], "time": slot}
