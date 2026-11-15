# Telegram Dental Clinic Assistant

A Telegram assistant for clinic FAQs, appointment booking, patient profiles, reminders, and human handoff. It uses an OpenAI-compatible LLM API and SQLite.

## Main files

| File | Purpose |
|---|---|
| `bot.py` | Telegram handlers, confirmations, reminders, and staff handoff notifications |
| `llm.py` | LLM prompts, tool definitions, guarded tool execution, and orchestration |
| `appointments.py` | SQLite patient profiles, appointments, pending actions, reminders, and handoffs |
| `audit.py` | Append-only audit events and filtered retrieval for future staff tooling |
| `conversation_store.py` | Conversation history, rolling summaries, and saved Telegram display names |
| `document_search.py` | FAQ retrieval |
| `calculator.py` | Validated arithmetic |
| `config.py` | Environment configuration |
| `clinic_faq.md` | Clinic FAQ source |
| `.env.example` | Configuration template |

## Run

```bash
pip install python-telegram-bot requests python-dotenv
```

Copy `.env.example` to `.env`, fill in the Telegram and LLM settings, then run:

```bash
python bot.py
```

Configure clinic hours, timezone, reminders, and staff notification settings in `.env`. SQLite databases are created beside the Python modules.

## Audit trail

Important events are stored in `clinic.sqlite3` in the `audit_logs` table. Events include appointment booking/cancellation/moves; patient profile creation and changes; prepared, declined, cleared, and expired appointment actions; AI tool calls and failures; handoff creation/escalation/notification; reminder delivery; and selected patient bot commands.

Each event records a UTC timestamp, actor type and ID, action, affected entity, status, and structured metadata. Appointment and patient-profile mutations write their audit event in the same SQLite transaction as the underlying change. Database triggers reject normal UPDATE and DELETE statements against audit rows.

For privacy, audit records do not contain chat transcripts, API keys, or free-form patient messages. Patient profile creation and update events retain the actual name/phone values in `old_values` and `new_values`, but only for fields that changed. This allows staff to identify exactly what was changed. Because these records contain personally identifiable information, restrict access to the SQLite database and its backups. Appointment date/time changes are also retained for traceability. The audit log is separate from conversation memory, so `/reset` does not erase it. Existing audit entries created before this change remain redacted; their original values cannot be recovered from the audit table.

The backend exposes `audit.list_events(...)` for filtered and paginated retrieval. No admin dashboard or HTTP endpoint is included.

**Deployment note:** this is an application-level audit trail, not tamper-proof forensic storage. Anyone with direct filesystem/database access can replace the SQLite file or remove its triggers. Restrict database and backup access, protect backups, and define a clinic-approved retention and access policy before using real patient data. The sample FAQ is not verified clinic policy.


## Telegram update idempotency

Every registered incoming Telegram handler claims the Telegram `update_id in a SQLite ledger before running. The ID is the stable identifier for a Telegram update; message text is not used as a deduplication key. A primary-key insert makes concurrent claims atomic, so only one handler invocation can execute for a given update ID. If SQLite cannot claim an update, the handler fails closed and does not run its business logic.

The ledger has three states: `processing`, `completed`, and `failed`. Completed and failed rows are terminal: a duplicate is ignored in either state. This is intentionally an **at-most-once** policy, not a promise of exactly-once processing. If the process crashes after claiming an update, its row remains `processing` and blocks automatic replay. Do not automatically reset stale processing rows: a booking or other side effect may already have committed before the crash. Investigate the affected update and related appointment/audit records before any manual recovery.

At startup, the bot removes completed/failed ledger rows older than 30 days. Processing rows are never removed by this cleanup. The retention window is longer than Telegram's normal update retry window, but an extremely old replay after its ledger row has been purged could be processed again. Keep the SQLite database on persistent storage and include it in protected backups. This feature protects incoming handler execution; Telegram message sends can still be ambiguous if Telegram accepts a message but the network fails before the bot receives acknowledgement, so outgoing delivery is not exactly-once.

Tests: `python -m unittest test_idempotency.py test_audit.py test_patient_audit.py -v`.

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

Tests: `python -m unittest test_usage_limits.py -v`.
