import sqlite3
from datetime import datetime, date as date_cls, timedelta
from pathlib import Path

DB = Path(__file__).with_name("clinic.sqlite3")
OPEN_HOUR, CLOSE_HOUR = 10, 21      # clinic hours 10:00-21:00 (change per clinic)
SLOT_MINUTES = 30
CLOSED_WEEKDAY = 4                  # Friday (Monday=0 ... Sunday=6)


def _conn():
    c = sqlite3.connect(DB)
    c.execute("""CREATE TABLE IF NOT EXISTS bookings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL, phone TEXT NOT NULL,
        day TEXT NOT NULL, slot TEXT NOT NULL, created TEXT NOT NULL,
        UNIQUE(day, slot))""")   # the database itself refuses two bookings at the same time
    return c


def _parse_day(day):
    try:
        d = datetime.strptime(str(day).strip(), "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("date must look like 2026-11-14")
    return d


def _all_slots():
    t = datetime(2000, 1, 1, OPEN_HOUR)
    end = datetime(2000, 1, 1, CLOSE_HOUR)
    out = []
    while t < end:
        out.append(t.strftime("%H:%M"))
        t += timedelta(minutes=SLOT_MINUTES)
    return out


def check_free_slots(day):
    """Return the free appointment times for one day (YYYY-MM-DD)."""
    try:
        d = _parse_day(day)
    except ValueError as e:
        return {"status": "error", "message": str(e)}
    if d < date_cls.today():
        return {"status": "error", "message": "that date is in the past"}
    if d.weekday() == CLOSED_WEEKDAY:
        return {"status": "closed", "message": "The clinic is closed on Fridays."}
    with _conn() as c:
        taken = {r[0] for r in c.execute("SELECT slot FROM bookings WHERE day=?", (d.isoformat(),))}
    free = [s for s in _all_slots() if s not in taken]
    if d == date_cls.today():
        now = datetime.now().strftime("%H:%M")
        free = [s for s in free if s > now]
    return {"status": "ok", "date": d.isoformat(), "free_slots": free}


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
                 datetime.now().isoformat(timespec="seconds")))
    except sqlite3.IntegrityError:   # someone booked the same slot a moment ago
        return {"status": "not_saved", "reason": "that time was just taken",
                "free_slots": check_free_slots(day).get("free_slots", [])}
    return {"status": "saved", "appointment_id": cur.lastrowid, "name": name.strip(),
            "phone": phone.strip(), "date": free["date"], "time": slot}
