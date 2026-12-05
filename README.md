# Telegram Dental Clinic Assistant

A Telegram assistant for clinic FAQs, appointment booking, patient profiles, reminders, and human handoff. It uses an OpenAI-compatible LLM API and SQLite.

## Main files

| File | Purpose |
|---|---|
| `app/handlers/bot.py` | Telegram handlers, confirmations, reminders, and staff handoff notifications |
| `app/services/llm.py` | LLM prompts, tool definitions, guarded tool execution, and orchestration |
| `app/services/appointments.py` | Patient, appointment, reminder, and handoff use cases |
| `app/repositories/audit.py` | Append-only audit events and filtered retrieval |
| `app/repositories/conversation_store.py` | Conversation history, rolling summaries, and saved Telegram display names |
| `app/utils/document_search.py` | FAQ retrieval |
| `app/utils/calculator.py` | Validated arithmetic |
| `app/config/settings.py` | Environment configuration |
| `clinic_faq.md` | Clinic FAQ source |
| `.env.example` | Configuration template |

## Run

```bash
python -m pip install -r requirements.txt
```

## Semantic FAQ search

FAQ semantic search stores text chunks and their vectors in a separate SQLite database using `sqlite-vec`. It sends FAQ chunks and patient search queries to the configured OpenAI-compatible embeddings endpoint; the LLM answer still uses the retrieved FAQ passages as its only source for clinic facts.

Configure these values in `.env`:

```dotenv
FAQ_VECTOR_DATABASE_PATH=
FAQ_EMBEDDING_DIMENSIONS=
FAQ_MAX_COSINE_DISTANCE=
EMBEDDING_API_KEY=
EMBEDDING_BASE_URL=
EMBEDDING_MODEL=
```

`EMBEDDING_BASE_URL` is the API base URL; `/embeddings` is appended automatically. A URL ending in `/chat/completions` is also accepted and is converted to the sibling `/embeddings` endpoint. The API key is required. For Jina models, the client requests `retrieval.passage` embeddings for FAQ chunks and `retrieval.query` embeddings for patient questions. Set `FAQ_EMBEDDING_DIMENSIONS` to the exact output dimension of the selected model. If the embedding model or dimensions change, delete the FAQ vector database at `FAQ_VECTOR_DATABASE_PATH` before rebuilding it, since vectors from different models cannot be mixed and SQLite's vector table has a fixed dimension. Keep the `.env` file private.

After changing the FAQ or embedding model, rebuild the index from the project root:

```powershell
python -m app.services.faq_indexer
```

The command chunks the configured `DOCUMENT_PATH`, requests embeddings in batches, then replaces the stored index only after all embedding calls succeed. Search returns at most four passages whose cosine distance is at most `FAQ_MAX_COSINE_DISTANCE`; tune that cutoff against representative clinic questions. If no passages meet the cutoff, the bot should use its existing staff handoff behavior instead of guessing.

The `sqlite-vec` extension is pre-v1; review package release notes before upgrading it. Back up `faq_vectors.sqlite3` if you need to preserve the index, or rebuild it from the FAQ source file.

Copy `.env.example` to `.env`, fill in the Telegram and LLM settings, then run from the root:

```bash
python -m app.main
```

Configure clinic hours, timezone, reminders, and staff notification settings in `.env`. SQLite databases are stored at the project root by default. Configure `CLINIC_DATABASE_PATH` and `CONVERSATION_DATABASE_PATH` in `.env` to override their locations.

## Audit trail

Important events are stored in `clinic.sqlite3` in the `audit_logs` table. Events include appointment booking/cancellation/moves; patient profile creation and changes; prepared, declined, cleared, and expired appointment actions; AI tool calls and failures; handoff creation/escalation/notification; reminder delivery; and selected patient bot commands.

Each event records a UTC timestamp, actor type and ID, action, affected entity, status, and structured metadata. Appointment and patient-profile mutations write their audit event in the same SQLite transaction as the underlying change. Database triggers reject normal UPDATE and DELETE statements against audit rows.

For privacy, audit records do not contain chat transcripts, API keys, or free-form patient messages. Patient profile creation and update events retain the actual name/phone values in `old_values` and `new_values`, but only for fields that changed. This allows staff to identify exactly what was changed. Because these records contain personally identifiable information, restrict access to the SQLite database and its backups. Appointment date/time changes are also retained for traceability. The audit log is separate from conversation memory, so `/reset` does not erase it. Existing audit entries created before this change remain redacted; their original values cannot be recovered from the audit table.

The backend exposes `audit.list_events(...)` for filtered and paginated retrieval. No admin dashboard or HTTP endpoint is included.

**Deployment note:** this is an application-level audit trail, not tamper-proof forensic storage. Anyone with direct filesystem/database access can replace the SQLite file or remove its triggers. Restrict database and backup access, protect backups, and define a clinic-approved retention and access policy before using real patient data. The sample FAQ is not verified clinic policy.


## Patient accounts and access boundaries

Patient records and Telegram identities are stored separately:

- patients.id is the clinic's internal patient-record identifier.
- patient_accounts.telegram_user_id is the unique Telegram account identifier.
- patient_accounts.patient_id links one Telegram account to at most one patient record. The database also prevents one patient record from being linked to multiple Telegram accounts.
- bookings.account_id identifies the Telegram account that owns a booking. The existing bookings.user_id is retained as the Telegram delivery destination for reminders.

When a private Telegram user first interacts with the bot, an active account row is created from Telegram's authenticated effective_user.id. The patient profile is created and linked only when that same account saves its own profile. There is no bot command or tool that accepts a patient ID to claim an existing record. Supplying another person's name or phone creates a separate profile under the caller's own account; it does not grant access to the other profile.

Account access can be revoked through the internal appointments.revoke_telegram_account(user_id, actor_id=..., reason=...) function. It is not exposed as a patient-facing command. Revoked accounts cannot use the bot's protected handlers, read their linked profile, or receive scheduled appointment reminders. Account recovery or transfer must be handled by a trusted operator using a controlled procedure and must be audited; do not let a patient self-select another patient record.

The database migration runs automatically on the first database access after this version is deployed. It converts existing Telegram-ID-keyed patient rows into patients plus patient_accounts, and backfills booking ownership only where the old booking already contains a Telegram user_id. Bookings with a NULL owner remain unlinked. **Back up clinic.sqlite3 before deploying this migration**, and verify the backup can be restored. The migration deliberately does not use phone-number matching to infer ownership.

**Identity limitation:** a Telegram user ID identifies a Telegram account, not the real-world person using it. This free design prevents cross-account record access and casual account claiming, but it does not verify that a Telegram account belongs to the named patient. A compromised or shared Telegram account can still access its own linked data. Do not treat this as sufficient identity assurance for a real clinic's sensitive medical records without an additional clinic-approved verification process.

Account-related audit events include account.created, account.linked, account.link_rejected, account.access_denied, account.revoked, and patient.access_denied. These events record identifiers and operation metadata, not patient phone numbers or names. Existing patient profile audit events continue to record changed profile values, so restrict access to the database and backups.

Tests: `python -m unittest discover -s tests -v`.

## Telegram update idempotency

Every registered incoming Telegram handler claims the Telegram `update_id in a SQLite ledger before running. The ID is the stable identifier for a Telegram update; message text is not used as a deduplication key. A primary-key insert makes concurrent claims atomic, so only one handler invocation can execute for a given update ID. If SQLite cannot claim an update, the handler fails closed and does not run its business logic.

The ledger has three states: `processing`, `completed`, and `failed`. Completed and failed rows are terminal: a duplicate is ignored in either state. This is intentionally an **at-most-once** policy, not a promise of exactly-once processing. If the process crashes after claiming an update, its row remains `processing` and blocks automatic replay. Do not automatically reset stale processing rows: a booking or other side effect may already have committed before the crash. Investigate the affected update and related appointment/audit records before any manual recovery.

At startup, the bot removes completed/failed ledger rows older than 30 days. Processing rows are never removed by this cleanup. The retention window is longer than Telegram's normal update retry window, but an extremely old replay after its ledger row has been purged could be processed again. Keep the SQLite database on persistent storage and include it in protected backups. This feature protects incoming handler execution; Telegram message sends can still be ambiguous if Telegram accepts a message but the network fails before the bot receives acknowledgement, so outgoing delivery is not exactly-once.

Tests: `python -m unittest discover -s tests -v`.

## Patient commands

- `/start` starts the conversation.
- `/reset` clears conversational memory and pending actions, but does not delete the clinic profile or audit trail.
- `/name Your Name` saves the conversational display name.
- `/profile` displays the patient's saved clinic contact details.

Patients can ask the assistant to book, move, or cancel appointments. Appointment changes require a separate explicit confirmation.


## Per-patient LLM usage limits

LLM calls are limited independently for each Telegram user. The defaults are 5 accepted requests in a rolling 60-second window, 50 accepted requests in a rolling 24-hour window, and a maximum incoming text length of 2,000 characters. Configure these values in `.env`:

```dotenv
LLM_USER_REQUESTS_PER_MINUTE=5
LLM_USER_REQUESTS_PER_24H=50
LLM_MAX_INPUT_CHARS=2000
```

All values must be positive integers. Changes take effect on the next request. The limiter records accepted requests in the same persistent `clinic.sqlite3` database used by appointments and idempotency. SQLite write transactions serialize concurrent checks so simultaneous messages cannot all pass the same remaining quota. If the usage database cannot be checked, the bot fails closed and does not call the LLM.

The 24-hour quota is a rolling window, not a calendar-day reset. A request rejected by a limit is not counted as an accepted request. The limit applies to the main LLM interaction; the current urgent-keyword handoff and pending appointment confirmation paths are handled before the LLM and remain available. This is a request-count limit, not a precise spending cap: one accepted interaction may make several model API calls (tool rounds and summarization).

The maximum input length is checked in `llm_answer` before memory retrieval, FAQ work, or any provider call. The bot replies with the configured maximum when a message is too long.

Tests: `python -m unittest discover -s tests -v`.


## Development setup

Install the pinned-compatible runtime dependency ranges from the repository manifest:

```powershell
python -m pip install -r requirements.txt
```

Run the complete test suite:

```powershell
python -m unittest discover -s tests -v
```

The test suite is organized under `tests/unit/`, `tests/integration/`, and `tests/security/`. Application implementation code lives in `app/`; small root-level compatibility modules preserve older imports and the `python bot.py` startup command.

## SQLite backups

Before deploying database migrations or changing production data, create and verify a backup:

```powershell
python scripts/backup_database.py
```

The script uses SQLite's online backup API and runs an integrity check on the resulting backup. Backups are written to the ignored `backups/` directory by default. Keep backups private because they may contain patient information.


## Refactored package layout

Application code now lives under `app/`:

- `app/handlers/`: Telegram update handlers and transport integration.
- `app/services/`: appointment and LLM application workflows.
- `app/repositories/`: SQLite persistence for audit, conversation history, idempotency, and usage limits.
- `app/database/`: shared SQLite connection configuration and canonical database paths.
- `app/config/`: environment configuration.
- `app/utils/`: FAQ retrieval and calculator utilities.

The root-level Python modules are compatibility shims for existing imports and scripts. They point to the package implementations rather than maintaining duplicate code. Keep new implementation code inside `app/`.

You can start the bot with either `python bot.py` (backward-compatible) or `python -m app.main`.
