"""Append-only audit logging backed by PostgreSQL.

Do not store chat transcripts, API keys, or free-form patient messages.
Patient profile audit events may contain changed name/phone values; restrict
access to the database and its backups. Domain changes should record events
using the same transaction as the domain change.
"""
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from database.connection import connection_scope


def _utc_timestamp(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        raise ValueError("audit date filters must be datetime values or ISO timestamps")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def ensure_schema(connection=None):
    """Compatibility no-op: Alembic owns all schema changes."""
    return None


def record_event(connection, *, actor_type, actor_id=None, action, entity_type,
                 entity_id=None, status="success", old_values=None, new_values=None, metadata=None):
    connection.execute(
        """INSERT INTO audit_logs
        (occurred_at, actor_type, actor_id, action, entity_type, entity_id, status,
         old_values, new_values, metadata)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (datetime.now(timezone.utc), str(actor_type),
         None if actor_id is None else str(actor_id), str(action), str(entity_type),
         None if entity_id is None else str(entity_id), str(status),
         Jsonb(old_values) if old_values is not None else None,
         Jsonb(new_values) if new_values is not None else None,
         Jsonb(metadata) if metadata is not None else None),
    )


def log_event(**event):
    with connection_scope() as connection:
        record_event(connection, **event)


def list_events(*, actor_type=None, actor_id=None, action=None, entity_type=None,
                entity_id=None, since=None, until=None, limit=100, offset=0):
    """Filtered, paginated audit reader. No admin interface is included."""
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
        values.append(_utc_timestamp(since))
    if until is not None:
        filters.append("occurred_at <= ?")
        values.append(_utc_timestamp(until))
    where = (" WHERE " + " AND ".join(filters)) if filters else ""

    with connection_scope() as connection:
        cursor = connection.execute(
            "SELECT * FROM audit_logs" + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
            (*values, limit, offset),
        )
        columns = [column.name for column in cursor.description]
        rows = cursor.fetchall()
    result = []
    for row in rows:
        item = dict(zip(columns, row))
        return_metadata = item.pop("metadata", None)
        item["metadata"] = return_metadata
        result.append(item)
    return result
