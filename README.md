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

## Patient commands

- `/start` starts the conversation.
- `/reset` clears conversational memory and pending actions, but does not delete the clinic profile or audit trail.
- `/name Your Name` saves the conversational display name.
- `/profile` displays the patient's saved clinic contact details.

Patients can ask the assistant to book, move, or cancel appointments. Appointment changes require a separate explicit confirmation.
