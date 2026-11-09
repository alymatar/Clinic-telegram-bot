from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from config import load_config
from llm import llm_answer, clear_memory
from conversation_store import save_name
from appointments import pending_handoffs, mark_handoff_notified, due_reminders, mark_reminder_sent
import os
import asyncio
import logging
import requests

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # keeps the bot token out of the logs
log = logging.getLogger("bot")


def is_authorized(update: Update, allowed_user_id: int) -> bool:
    user = update.effective_user
    chat = update.effective_chat

    if user is None or chat is None:
        return False

    return user.id == allowed_user_id and chat.type == "private"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    allowed_user_id = context.bot_data["allowed_user_id"]
    if not is_authorized(update, allowed_user_id):
        return
    message = update.message
    if message is None:
        return
    await message.reply_text("Hi there")


async def echo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    allowed_user_id = context.bot_data["allowed_user_id"]
    if not is_authorized(update, allowed_user_id):
        return
    message = update.message
    if message is None:
        return
    await message.reply_text(message.text)


async def llm_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    allowed_user = context.bot_data["allowed_user_id"]
    if not is_authorized(update, allowed_user):
        return
    message = update.message
    if not message:
        return
    try:
        answer = await asyncio.to_thread(
            llm_answer,
            message.text,
            update.effective_user.id,
        )
    except requests.Timeout:
        log.exception("LLM ERROR")
        await message.reply_text("The model is taking longer than expected")
        return
    except requests.HTTPError as e:
        log.exception("LLM ERROR")
        log.error("Model said: %s", getattr(e.response, "text", "")[:500])
        await message.reply_text("The model service could not complete the request.")
        return
    except requests.RequestException:
        log.exception("LLM ERROR")
        await message.reply_text("I could not connect to the model service.")
        return
    except (ValueError, KeyError, TypeError, ZeroDivisionError):
        log.exception("LLM ERROR")
        await message.reply_text("I could not process that request. Please try again.")
        return

    await message.reply_text(answer)
    await notify_staff(context)


async def notify_staff(context):
    """Send any waiting handoff alerts to the clinic staff chat (STAFF_TELEGRAM_ID, default = the allowed user)."""
    raw_id = (os.getenv("STAFF_TELEGRAM_ID") or "").strip()
    try:
        staff_id = int(raw_id) if raw_id else int(context.bot_data["allowed_user_id"])
    except ValueError:
        # STAFF_TELEGRAM_ID must be a NUMBER (like 123456789), not a @username.
        log.error("STAFF_TELEGRAM_ID=%r is not a number; alerts are sent to the allowed user instead", raw_id)
        staff_id = int(context.bot_data["allowed_user_id"])
    for h in pending_handoffs():
        text = (
            ("URGENT - " if h["urgent"] else "")
            + "Patient needs a person\n"
            + f"Name: {h['name'] or 'unknown'}\nPhone: {h['phone'] or 'unknown'}\n"
            + f"Reason: {h['reason']}\nLast message: {h['last_message']}\nTime: {h['created']}"
        )
        try:
            await context.bot.send_message(chat_id=staff_id, text=text)
            mark_handoff_notified(h["id"])
        except Exception:
            log.exception("STAFF NOTIFY ERROR (will retry on the next message)")


async def non_text_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Voice notes, photos, stickers, files: not supported yet, so say so instead of staying silent."""
    allowed_user = context.bot_data["allowed_user_id"]
    if not is_authorized(update, allowed_user):
        return
    message = update.message
    if message is None:
        return
    await message.reply_text(
        "\u0645\u0639\u0644\u0634\u060c \u0623\u0646\u0627 \u0628\u0642\u062f\u0631 \u0623\u0642\u0631\u0623 \u0627\u0644\u0631\u0633\u0627\u0626\u0644 \u0627\u0644\u0646\u0635\u064a\u0629 \u0628\u0633. \u0645\u0645\u0643\u0646 \u062a\u0643\u062a\u0628\u0644\u064a \u0631\u0633\u0627\u0644\u062a\u0643\u061f\n"
        "Sorry, I can only read text messages for now. Could you please type your message?"
    )


async def reset_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    allowed_user = context.bot_data["allowed_user_id"]
    if not is_authorized(update, allowed_user):
        return
    message = update.message
    if message is None:
        return

    clear_memory(update.effective_user.id)

    await message.reply_text("Conversation reset.")


async def set_user_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    allowed_user = context.bot_data["allowed_user_id"]
    if not is_authorized(update, allowed_user):
        return

    message = update.message
    if message is None:
        return
    if not context.args:
        await message.reply_text("Set your saved name with /name Your Name")
        return

    try:
        save_name(update.effective_user.id, " ".join(context.args))
    except ValueError as error:
        await message.reply_text(str(error))
        return

    await message.reply_text("I\u2019ll remember that name.")


async def reminder_loop(application):
    """Every few minutes: send a reminder to patients whose appointment is within REMINDER_HOURS."""
    await asyncio.sleep(20)
    while True:
        try:
            for r in due_reminders():
                text = (
                    f"\u062a\u0630\u0643\u064a\u0631: \u0639\u0646\u062f\u0643 \u0645\u0639\u0627\u062f \u0641\u064a \u0627\u0644\u0639\u064a\u0627\u062f\u0629 {r['day']} \u0627\u0644\u0633\u0627\u0639\u0629 {r['slot']}. "
                    "\u0644\u0648 \u0645\u062d\u062a\u0627\u062c \u062a\u0644\u063a\u064a \u0623\u0648 \u062a\u063a\u064a\u0631 \u0627\u0644\u0645\u0639\u0627\u062f \u0627\u0643\u062a\u0628\u0644\u064a.\n"
                    f"Reminder: you have an appointment at the clinic on {r['day']} at {r['slot']}. "
                    "If you need to cancel or move it, just write to me."
                )
                try:
                    await application.bot.send_message(chat_id=int(r["user_id"]), text=text)
                    mark_reminder_sent(r["booking_id"], r["day"], r["slot"])
                    log.info("reminder sent for booking %s", r["booking_id"])
                except Exception:
                    log.exception("REMINDER SEND ERROR (will retry)")
        except Exception:
            log.exception("REMINDER LOOP ERROR")
        await asyncio.sleep(300)


async def _post_init(application):
    application.bot_data["reminder_task"] = asyncio.create_task(reminder_loop(application))


def main():
    config = load_config()
    import os
    builder = (
        Application.builder()
        .token(config["bot_token"])
        .connect_timeout(30)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(30)
    )
    proxy = os.getenv("TELEGRAM_PROXY", "").strip()
    if proxy:  # example: http://127.0.0.1:10809 or socks5://127.0.0.1:1080
        builder = builder.proxy(proxy).get_updates_proxy(proxy)
    application = builder.post_init(_post_init).build()
    application.bot_data["allowed_user_id"] = config["allowed_user_id"]
    application.add_handler(CommandHandler("start", start))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, llm_messages))
    application.add_handler(CommandHandler("reset", reset_conversation))
    application.add_handler(MessageHandler(~filters.TEXT & ~filters.COMMAND & ~filters.StatusUpdate.ALL, non_text_messages))
    application.add_handler(CommandHandler("name", set_user_name))
    application.run_polling(bootstrap_retries=3)


if __name__ == "__main__":
    main()
