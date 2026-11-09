import sqlite3
from datetime import datetime
from pathlib import Path

DB = Path(__file__).with_name("appointments.sqlite3")


def _conn():
    c = sqlite3.connect(DB)
    c.execute("""CREATE TABLE IF NOT EXISTS appointments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL, phone TEXT NOT NULL, time TEXT NOT NULL,
        created TEXT NOT NULL)""")
    return c


def save_appointment(name, phone, time):
    """Save one booking. All three values are required text."""
    missing = [
        label
        for label, v in (("name", name), ("phone", phone), ("time", time))
        if not isinstance(v, str) or not v.strip()
    ]
    if missing:
        # Not saved. Tell the model what is missing so it asks the patient.
        return {
            "status": "not_saved",
            "missing": missing,
            "instruction": "Ask the patient for the missing details, then call save_appointment again.",
        }
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO appointments (name, phone, time, created) VALUES (?,?,?,?)",
            (name.strip(), phone.strip(), time.strip(), datetime.now().isoformat(timespec="seconds")),
        )
    return {"status": "saved", "appointment_id": cur.lastrowid,
            "name": name.strip(), "phone": phone.strip(), "time": time.strip()}
