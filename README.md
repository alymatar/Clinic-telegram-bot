# Telegram Dental Clinic Assistant

A Telegram assistant for clinic FAQs, appointment booking, patient profiles, reminders, and staff handoff. Application data is stored in PostgreSQL. The bot uses an OpenAI-compatible LLM API.

## Stack

- Python 3.11+
- python-telegram-bot
- PostgreSQL 16+
- SQLAlchemy 2.x connection pool and Alembic schema migrations
- psycopg 3

## Local setup

1. Install Docker Desktop or provide a PostgreSQL 16+ database.
2. Copy `.env.example` to `.env`.
3. Set a strong `POSTGRES_PASSWORD` and use the same password in `DATABASE_URL`. Keep Telegram and LLM credentials in `.env`; never commit that file.
4. Start PostgreSQL:

   ```bash
   docker compose up -d db
   ```

5. Install dependencies and create the database schema:

   ```bash
   python -m pip install -r requirements.txt
   alembic upgrade head
   ```

6. Configure `TELEGRAM_BOT_TOKEN`, `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`, and the clinic settings in `.env`.
7. Start the bot:

   ```bash
   python bot.py
   ```

The bot checks the PostgreSQL connection at startup and refuses to start if the database is unavailable. Apply Alembic migrations before launching it.

### Reset an earlier empty development database

The initial PostgreSQL revision was adjusted during this rebuild, and the project intentionally does not provide a migration path from the unfinished draft schema. If you already started that earlier draft locally and ran its migration, reset the empty development database before applying the current schema:

```bash
docker compose down -v
docker compose up -d db
alembic upgrade head
```

**Warning:** `docker compose down -v` deletes the local PostgreSQL volume and all data in it. Use it only if that database contains no data you need. Do not run it against a production database.

## Database design

All persistent application data uses the same PostgreSQL database:

- Patient records and Telegram account ownership
- Appointments, reminders, staff handoffs, and pending confirmations
- Append-only audit events
- Telegram update idempotency ledger
- Per-user LLM usage events
- Conversation messages, rolling summaries, and display names

Alembic owns schema creation and changes. Application requests do not create or alter tables. The old SQLite databases are not migrated; this rebuild intentionally starts with a fresh PostgreSQL database before real patient data is entered. Old `.sqlite3` files are not read by the new application.

### Patient account boundaries

- `patients.id` is the clinic's internal patient-record identifier.
- `patient_accounts.telegram_user_id` identifies the Telegram account.
- A unique constraint allows one patient record to be linked to at most one Telegram account, and one Telegram account to at most one patient record.
- Each booking stores its owning `account_id` and Telegram `user_id`; a composite PostgreSQL foreign key requires both values to belong to the same patient account. Patient booking queries are scoped to that account.
- A Telegram user can only create or update the profile linked to their own Telegram account. The bot does not let a patient claim another record using a phone number or patient ID.
- `appointments.revoke_telegram_account(...)` is an internal operator function, not a patient-facing command.

A Telegram ID identifies a Telegram account, not the real-world person. A compromised or shared Telegram account can access the data linked to that account. This design prevents casual cross-account access; it is not a full patient identity-verification system.

### Appointment consistency

PostgreSQL enforces a unique constraint on `(day, slot)`, so two users cannot book the same slot even if they both checked availability at the same time. Appointment ownership is enforced in the database query, not only in the LLM prompt.

### Idempotency

Each incoming Telegram update is claimed in `telegram_processed_updates` using Telegram's unique `update_id`. The primary key allows only one handler invocation to claim a given update. States are `processing`, `completed`, and `failed`.

The policy is intentionally at-most-once, not exactly-once. A crash after claiming an update can leave it in `processing`, which blocks automatic replay. Do not automatically reset such rows: first investigate whether the related business operation already committed. Confirmed appointment actions retain their pending record until the action returns; booking, cancellation, and move confirmations also check for an already-applied result so a crash between the business commit and confirmation acknowledgement can be recovered safely. Completed and failed rows older than 30 days are cleaned up; processing rows are never automatically deleted. Telegram message delivery itself can still be ambiguous if Telegram accepts a message but the acknowledgement is lost.

### LLM usage limits

Defaults are 5 accepted requests per user per rolling minute, 50 per user per rolling 24 hours, and 2,000 characters per incoming message. Configure:

```dotenv
LLM_USER_REQUESTS_PER_MINUTE=5
LLM_USER_REQUESTS_PER_24H=50
LLM_MAX_INPUT_CHARS=2000
```

The quota check is transactionally serialized per Telegram user using a PostgreSQL advisory lock. Different users can proceed concurrently. Rejected requests are not counted. This is a request-count limit, not a precise provider-token or spending cap: one accepted interaction can result in multiple provider calls.

### Audit log

Important clinic operations are written to `audit_logs`. Audit events contain UTC timestamps, actor and entity identifiers, action, status, and structured JSONB fields. Patient profile events retain the actual old/new values for fields changed, so access to the database and backups must be restricted.

PostgreSQL triggers reject ordinary UPDATE and DELETE statements against audit rows. This is an application audit trail, not tamper-proof forensic storage: a database owner or superuser can alter the schema or data. Protect database credentials and backups.

No admin dashboard or HTTP admin API is included.

## Backups

Use PostgreSQL-native backup and restore tools. Example:

```bash
pg_dump --format=custom --file=clinic.dump --host=localhost --port=5432 --username=clinic_bot clinic_bot
pg_restore --dbname=clinic_bot --host=localhost --port=5432 --username=clinic_bot clinic.dump
```

Test restores periodically in a separate database before relying on backups.

## Tests

The GitHub Actions workflow starts PostgreSQL 16, applies Alembic migrations, checks the database connection, and runs the test suite:

```bash
python -m unittest discover -v
```

The integration tests require a disposable PostgreSQL database configured by `DATABASE_URL`; its database name must end in `_test` (the CI database is `clinic_bot_test`). A safety helper refuses to truncate tables in any other database unless `ALLOW_DESTRUCTIVE_TEST_DATABASE=1` is explicitly set. Never set that override for a production database.

For local Docker development, create a separate test database and temporarily point the test process at it (PowerShell):

```powershell
docker compose exec db createdb -U clinic_bot clinic_bot_test
$env:DATABASE_URL = "postgresql+psycopg://clinic_bot:YOUR_PASSWORD@localhost:5432/clinic_bot_test"
alembic upgrade head
python -m unittest discover -v
Remove-Item Env:DATABASE_URL
```

Replace `YOUR_PASSWORD` with the password from `.env` (URL-encode special characters). Removing the temporary environment variable restores the application URL from `.env`.

## Main files

| File | Purpose |
|---|---|
| `bot.py` | Telegram handlers, confirmations, reminders, and staff handoff notifications |
| `llm.py` | LLM prompts, tool definitions, guarded tool execution, and orchestration |
| `appointments.py` | Patient accounts, appointments, pending actions, reminders, and handoffs |
| `audit.py` | Append-only audit events and filtered retrieval |
| `idempotency.py` | Durable Telegram update deduplication |
| `usage_limits.py` | Per-user rolling LLM quotas |
| `conversation_store.py` | Conversation history, summaries, and saved display names |
| `database/models.py` | SQLAlchemy schema metadata |
| `database/session.py` | Pooled PostgreSQL engine and connection health check |
| `database/connection.py` | PostgreSQL DB-API repository connection helper |
| `migrations/` | Alembic schema migrations |
| `document_search.py` | FAQ retrieval |
| `calculator.py` | Validated arithmetic |
| `config.py` | Environment configuration |
