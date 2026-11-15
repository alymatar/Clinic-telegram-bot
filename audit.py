"""Append-only audit logging for clinic operations.

Do not store chat transcripts, API keys, or free-form patient messages.
Patient profile audit events may contain the actual changed name/phone values
in old_values/new_values; restrict access to the database and its backups.
Domain changes should call record_event(connection, ...) inside the same transaction.
"""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DATABASE_PATH = Path(__file__).with_name("clinic.sqlite3")


def ensure_schema(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS audit_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, occurred_at TEXT NOT NULL,
        actor_type TEXT NOT NULL, actor_id TEXT, action TEXT NOT NULL,
        entity_type TEXT NOT NULL, entity_id TEXT,
        status TEXT NOT NULL DEFAULT 'success', old_values TEXT, new_values TEXT, metadata TEXT)""")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(occurred_at)")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_audit_actor ON audit_logs(actor_type, actor_id, occurred_at)")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_logs(entity_type, entity_id, occurred_at)")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_logs(action, occurred_at)")
    connection.execute("""CREATE TRIGGER IF NOT EXISTS audit_logs_no_update
        BEFORE UPDATE ON audit_logs BEGIN SELECT RAISE(ABORT, 'audit_logs is append-only'); END""")
    connection.execute("""CREATE TRIGGER IF NOT EXISTS audit_logs_no_delete
        BEFORE DELETE ON audit_logs BEGIN SELECT RAISE(ABORT, 'audit_logs is append-only'); END""")


def record_event(connection, *, actor_type, actor_id=None, action, entity_type,
                 entity_id=None, status="success", old_values=None, new_values=None, metadata=None):
    ensure_schema(connection)
    connection.execute(
        """INSERT INTO audit_logs
        (occurred_at, actor_type, actor_id, action, entity_type, entity_id, status,
         old_values, new_values, metadata) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (datetime.now(timezone.utc).isoformat(timespec="seconds"), str(actor_type),
         None if actor_id is None else str(actor_id), str(action), str(entity_type),
         None if entity_id is None else str(entity_id), str(status),
         json.dumps(old_values, ensure_ascii=False, sort_keys=True) if old_values is not None else None,
         json.dumps(new_values, ensure_ascii=False, sort_keys=True) if new_values is not None else None,
         json.dumps(metadata, ensure_ascii=False, sort_keys=True) if metadata is not None else None))


def log_event(**event):
    connection = sqlite3.connect(DATABASE_PATH, timeout=10)
    try:
        connection.execute("PRAGMA busy_timeout = 10000")
        ensure_schema(connection)
        with connection:
            record_event(connection, **event)
    finally:
        connection.close()


def list_events(*, actor_type=None, actor_id=None, action=None, entity_type=None,
                entity_id=None, since=None, until=None, limit=100, offset=0):
    """Filtered, paginated reader for future staff tooling; no admin UI is included."""
    try:
        limit, offset = max(1, min(int(limit), 500)), max(0, int(offset))
    except (TypeError, ValueError):
        raise ValueError("limit and offset must be integers")
    filters, values = [], []
    for column, value in (("actor_type", actor_type), ("actor_id", actor_id),
                          ("action", action), ("entity_type", entity_type), ("entity_id", entity_id)):
        if value is not None:
            filters.append(column + " = ?")
            values.append(str(value))
    if since is not None:
        filters.append("occurred_at >= ?")
        values.append(str(since))
    if until is not None:
        filters.append("occurred_at <= ?")
        values.append(str(until))
    where = (" WHERE " + " AND ".join(filters)) if filters else ""
    connection = sqlite3.connect(DATABASE_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        ensure_schema(connection)
        rows = connection.execute("SELECT * FROM audit_logs" + where +
                                  " ORDER BY id DESC LIMIT ? OFFSET ?", (*values, limit, offset)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            for field in ("old_values", "new_values", "metadata"):
                item[field] = json.loads(item[field]) if item[field] else None
            result.append(item)
        return result
    finally:
        connection.close()
