# Part 3: NovaDesk support bot (Telegram)

A Telegram bot that answers customer questions from a sample FAQ document, can do basic arithmetic, and remembers the conversation.

## Files
| File | Purpose |
|------|---------|
| `bot.py` | Telegram handlers (`/start`, `/reset`, `/name`, normal messages). Any patient can use the bot in a private chat; group chats are ignored. |
| `llm.py` | Calls the LLM with two tools (`search_document`, `calculate`), runs the tool, then asks the model for the final answer. |
| `document_search.py` | Splits the document into paragraphs and returns the top 3 by keyword overlap. |
| `calculator.py` | Safe add / subtract / multiply / divide with input checks. |
| `conversation_store.py` | SQLite memory: last 20 messages per user, plus a saved name that /reset does not delete. |
| `config.py` | Loads and validates settings from `.env`. |
| `novadesk_faq.md` | Sample document for the bot to search. |
| `.env.example` | Template of the settings you need. |

## Run
```
pip install python-telegram-bot requests python-dotenv
copy .env.example .env     (then fill in the values)
python bot.py
```
Configure `TELEGRAM_BOT_TOKEN`, `DOCUMENT_PATH`, and the LLM settings in `.env`. Patient access is open to private Telegram chats; `TELEGRAM_ALLOWED_USER_ID` is no longer used. Set `STAFF_TELEGRAM_ID` to the numeric clinic staff chat ID so handoff alerts go to staff.

## Commands
- `/start` greeting
- `/reset` clears the conversation history
- `/name Your Name` saves a conversational name used by the assistant
- `/profile` shows your saved clinic contact details

To change the name or phone on your clinic profile, ask in chat. The assistant will ask for the new value if needed and save it after you provide it.

## Failure handling
Timeouts, HTTP errors and bad input produce a short message to the user instead of a crash. The model may use at most one tool round per question.
