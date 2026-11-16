from contextlib import contextmanager
from functools import lru_cache
import os

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

load_dotenv(override=True)


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        raise RuntimeError("DATABASE_URL is required. Configure it in your .env file.")
    if not database_url.startswith("postgresql+psycopg://"):
        raise RuntimeError("DATABASE_URL must use postgresql+psycopg://")
    return create_engine(
        database_url,
        pool_pre_ping=True,
        pool_size=int(os.getenv("DB_POOL_SIZE", "5")),
        max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "10")),
        pool_recycle=1800,
        connect_args={"application_name": "telegram-clinic-bot"},
    )


@lru_cache(maxsize=1)
def get_session_factory():
    return sessionmaker(bind=get_engine(), class_=Session, expire_on_commit=False)


@contextmanager
def session_scope():
    """Yield a session and commit on success, rolling back on any exception."""
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def check_database_connection() -> bool:
    """Verify connectivity and that the application schema has been migrated."""
    required_tables = (
        "patients", "patient_accounts", "bookings", "reminders_sent", "handoffs",
        "pending_appointment_actions", "pending_profile_updates", "audit_logs",
        "telegram_processed_updates", "llm_usage_events", "messages", "summaries",
        "user_profiles",
    )
    checks = " AND ".join(
        "to_regclass('public." + table + "') IS NOT NULL"
        for table in required_tables
    )
    checks += " AND to_regclass('public.alembic_version') IS NOT NULL"
    checks += """ AND EXISTS (
        SELECT 1 FROM pg_constraint c JOIN pg_class t ON t.oid=c.conrelid
        JOIN pg_namespace n ON n.oid=t.relnamespace
        WHERE n.nspname='public' AND t.relname='bookings'
          AND c.conname='uq_bookings_day_slot' AND c.contype='u'
    )"""
    checks += """ AND EXISTS (
        SELECT 1 FROM pg_constraint c JOIN pg_class t ON t.oid=c.conrelid
        JOIN pg_namespace n ON n.oid=t.relnamespace
        WHERE n.nspname='public' AND t.relname='bookings'
          AND c.conname='fk_bookings_account_telegram_owner' AND c.contype='f'
    )"""
    checks += """ AND EXISTS (
        SELECT 1 FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relname='audit_logs'
          AND t.tgname='audit_logs_no_update' AND NOT t.tgisinternal
    )"""
    checks += """ AND EXISTS (
        SELECT 1 FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relname='audit_logs'
          AND t.tgname='audit_logs_no_delete' AND NOT t.tgisinternal
    )"""
    with get_engine().connect() as connection:
        return bool(connection.execute(text("SELECT " + checks)).scalar_one())


def dispose_engine() -> None:
    """Dispose pooled connections; useful for controlled shutdown and tests."""
    if get_engine.cache_info().currsize:
        get_engine().dispose()
        get_session_factory.cache_clear()
        get_engine.cache_clear()
