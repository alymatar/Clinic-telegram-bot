from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.error import NetworkError, TimedOut, RetryAfter
from config import load_config
from llm import llm_answer, clear_memory, URGENT_RE
from conversation_store import save_name
from appointments import (pending_handoffs, mark_handoff_notified, due_reminders,
                          mark_reminder_sent, get_pending_action, clear_pending_action,
                          confirm_pending_action, create_handoff, get_patient,
                          clear_pending_profile_update, ensure_telegram_account)
import os
import asyncio
import logging
import requests
import re
import unicodedata
from audit import log_event
from idempotency import idempotent_update, cleanup_processed_updates
from usage_limits import InputTooLong, UsageLimitExceeded, get_max_input_chars
from database.session import check_database_connection, dispose_engine

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # keeps the bot token out of the logs
log = logging.getLogger("bot")


async def safe_reply(message, text: str, retries: int = 3):
    for attempt in range(1, retries + 1):
        try:
            await message.reply_text(text)
            return True
        except RetryAfter as e:
            await asyncio.sleep(int(getattr(e, "retry_after", 3)) + 1)
        except (NetworkError, TimedOut) as e:
            log.warning("Telegram send failed (attempt %d/%d): %s", attempt, retries, e)
            if attempt < retries:
                await asyncio.sleep(1.5 * attempt)
        except Exception:
            log.exception("Unexpected error sending Telegram reply")
            return False
    log.error("Gave up sending Telegram reply after %d attempts", retries)
    return False


def confirmation_choice(text: str):
    normalized = unicodedata.normalize("NFKC", text or "").casefold().strip()
    normalized = re.sub(r"[.!؟?،,؛;]+$", "", normalized).strip()
    if normalized in {"yes", "confirm", "confirmed", "نعم", "أيوة", "ايوه", "أجل", "موافق"}:
        return "yes"
    if normalized in {"no", "cancel", "لا", "لأ", "الغاء", "إلغاء", "مش موافق"}:
        return "no"
    return None


def confirmation_reply(result):
    status = result.get("status")
    if status == "saved":
        return f"Your appointment is confirmed for {result['date']} at {result['time']}."
    if status == "cancelled":
        return f"Your appointment on {result['date']} at {result['time']} has been cancelled."
    if status == "moved":
        return f"Your appointment is moved to {result['new']['date']} at {result['new']['time']}."
    if status == "not_done" and result.get("reason") == "the requested time is no longer available":
        return "That time is no longer available. Please tell me another time or date."
    if status == "not_done" and result.get("reason") == "that time was just taken":
        return "That time was just taken. Please choose another available time."
    if status == "expired":
        return "That confirmation expired. Please ask me to set up the appointment action again."
    return "I couldn’t complete that appointment change. Please check the details and try again."


async def is_authorized(update: Update) -> bool:
    user = update.effective_user
    chat = update.effective_chat

    if user is None or chat is None:
        return False

    if chat.type != "private":
        return False
    try:
        account = await asyncio.to_thread(ensure_telegram_account, user.id)
    except Exception:
        log.exception("Could not verify Telegram account")
        if update.effective_message:
            await safe_reply(
                update.effective_message,
                "I can't verify your account right now. Please try again later.",
            )
        return False
    if account.get("status") != "active":
        if update.effective_message:
            await safe_reply(
                update.effective_message,
                "This Telegram account cannot access the clinic bot. Please contact the clinic.",
            )
        return False
    return True


@idempotent_update
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_authorized(update):
        return
    message = update.message
    if message is None:
        return
    try:
        await asyncio.to_thread(log_event, actor_type="patient", actor_id=str(update.effective_user.id),
                  action="bot.started", entity_type="telegram_user", entity_id=str(update.effective_user.id))
    except Exception:
        log.exception("AUDIT LOG ERROR for /start")
    await message.reply_text("Hi there! How can I help you today?")


@idempotent_update
async def llm_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_authorized(update):
        return
    message = update.message
    if not message:
        return
    if URGENT_RE.search(message.text or ""):
        await asyncio.to_thread(clear_pending_action, update.effective_user.id)
        try:
            handoff = await asyncio.to_thread(
                create_handoff,
                update.effective_user.id,
                "URGENT keyword in patient message (pain/swelling/bleeding/emergency)",
                message.text,
                urgent=True,
            )
        except Exception:
            log.exception("URGENT HANDOFF QUEUE ERROR")
            handoff = {"status": "failed", "clinic_phone": os.getenv("CLINIC_PHONE", "").strip()}
        delivered = handoff["status"] == "already_sent"
        if handoff.get("handoff_id") is not None and not delivered:
            delivered_ids = await notify_staff(context, {handoff["handoff_id"]})
            delivered = handoff["handoff_id"] in delivered_ids
        clinic_phone = handoff.get("clinic_phone") or ""
        is_arabic = bool(re.search(r"[\u0600-\u06ff]", message.text or ""))
        if delivered:
            reply = ("تم إبلاغ فريق العيادة وسيقوم أحدهم بالتواصل معك. لا أستطيع تقديم نصيحة طبية."
                     if is_arabic else
                     "Clinic staff have been notified and will contact you. I can’t provide medical advice.")
        else:
            phone_text = f" اتصل بالعيادة على {clinic_phone}." if clinic_phone else " من فضلك اتصل بالعيادة مباشرة."
            reply = ("تعذر إبلاغ فريق العيادة تلقائياً." + phone_text + " لا أستطيع تقديم نصيحة طبية."
                     if is_arabic else
                     "I couldn’t reach clinic staff automatically. "
                     + (f"Please call the clinic at {clinic_phone}. " if clinic_phone else "Please call the clinic directly. ")
                     + "I can’t provide medical advice.")
        await message.reply_text(reply)
        return
    pending = await asyncio.to_thread(get_pending_action, update.effective_user.id)
    if pending:
        choice = confirmation_choice(message.text)
        if choice == "yes":
            result = await asyncio.to_thread(confirm_pending_action, update.effective_user.id)
            await message.reply_text(confirmation_reply(result))
            return
        if choice == "no":
            await asyncio.to_thread(clear_pending_action, update.effective_user.id, reason="patient_declined")
            await message.reply_text("Okay, I cancelled that pending appointment action.")
            return
        await asyncio.to_thread(clear_pending_action, update.effective_user.id, reason="superseded_by_new_message")
    try:
        answer = await asyncio.to_thread(
            llm_answer,
            message.text,
            update.effective_user.id,
        )
    except UsageLimitExceeded as e:
        await message.reply_text(
            f"You have reached the message limit. Please try again in about {e.retry_after} seconds."
        )
        return
    except InputTooLong:
        await message.reply_text(
            f"Your message is too long. Please keep it under {get_max_input_chars()} characters."
        )
        return
    except ValueError:
        log.exception("LLM INPUT ERROR")
        await message.reply_text("I could not process that request. Please try again.")
        return
    except requests.Timeout:
        log.exception("LLM ERROR")
        await message.reply_text("The model is taking longer than expected")
        return
    except requests.HTTPError as e:
        log.exception("LLM ERROR")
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

    await safe_reply(message, answer)
    await notify_staff(context)


async def notify_staff(context, handoff_ids=None):
    """Send waiting handoff alerts to the separately configured clinic staff chat."""
    raw_id = (os.getenv("STAFF_TELEGRAM_ID") or "").strip()
    try:
        staff_id = int(raw_id)
    except ValueError:
        log.error("STAFF_TELEGRAM_ID must be a numeric Telegram chat ID; staff alerts remain pending")
        return set()
    delivered = set()
    for h in await asyncio.to_thread(pending_handoffs):
        if handoff_ids is not None and h["id"] not in handoff_ids:
            continue
        text = (
            ("URGENT - " if h["urgent"] else "")
            + "Patient needs a person\n"
            + f"Name: {h['name'] or 'unknown'}\nPhone: {h['phone'] or 'unknown'}\n"
            + f"Reason: {h['reason']}\nLast message: {h['last_message']}\nTime: {h['created']}"
        )
        try:
            await context.bot.send_message(chat_id=staff_id, text=text)
            delivered.add(h["id"])
        except Exception as notify_error:
            log.exception("STAFF NOTIFY ERROR (will retry on the next message)")
            try:
                await asyncio.to_thread(log_event, actor_type="system", actor_id="staff_notification",
                          action="handoff.notification_failed", entity_type="handoff",
                          entity_id=str(h["id"]), status="failed",
                          metadata={"error_type": type(notify_error).__name__})
            except Exception:
                log.exception("AUDIT LOG ERROR for failed handoff notification")
            continue
        try:
            await asyncio.to_thread(mark_handoff_notified, h["id"])
        except Exception:
            # Telegram accepted the alert, so report it as delivered even if
            # the local acknowledgement fails and a later retry duplicates it.
            log.exception("STAFF NOTIFY ACK ERROR")
    return delivered


@idempotent_update
async def non_text_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Voice notes, photos, stickers, files: not supported yet, so say so instead of staying silent."""
    if not await is_authorized(update):
        return
    message = update.message
    if message is None:
        return
    await message.reply_text(
        "\u0645\u0639\u0644\u0634\u060c \u0623\u0646\u0627 \u0628\u0642\u062f\u0631 \u0623\u0642\u0631\u0623 \u0627\u0644\u0631\u0633\u0627\u0626\u0644 \u0627\u0644\u0646\u0635\u064a\u0629 \u0628\u0633. \u0645\u0645\u0643\u0646 \u062a\u0643\u062a\u0628\u0644\u064a \u0631\u0633\u0627\u0644\u062a\u0643\u061f\n"
        "Sorry, I can only read text messages for now. Could you please type your message?"
    )


@idempotent_update
async def reset_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_authorized(update):
        return
    message = update.message
    if message is None:
        return

    await asyncio.to_thread(clear_memory, update.effective_user.id)
    await asyncio.to_thread(clear_pending_action, update.effective_user.id, reason="conversation_reset")
    await asyncio.to_thread(clear_pending_profile_update, update.effective_user.id)
    try:
        await asyncio.to_thread(log_event, actor_type="patient", actor_id=str(update.effective_user.id),
                  action="conversation.reset", entity_type="telegram_user",
                  entity_id=str(update.effective_user.id))
    except Exception:
        log.exception("AUDIT LOG ERROR for /reset")

    await message.reply_text("Conversation reset.")


@idempotent_update
async def set_user_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_authorized(update):
        return

    message = update.message
    if message is None:
        return
    if not context.args:
        await message.reply_text("Set your saved name with /name Your Name")
        return

    try:
        await asyncio.to_thread(save_name, update.effective_user.id, " ".join(context.args))
    except ValueError as error:
        await message.reply_text(str(error))
        return

    try:
        await asyncio.to_thread(log_event, actor_type="patient", actor_id=str(update.effective_user.id),
                  action="conversation.display_name_updated", entity_type="telegram_user",
                  entity_id=str(update.effective_user.id))
    except Exception:
        log.exception("AUDIT LOG ERROR for /name")
    await message.reply_text("I\u2019ll remember that name.")


@idempotent_update
async def show_patient_profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_authorized(update):
        return
    message = update.message
    if message is None:
        return
    profile = await asyncio.to_thread(get_patient, update.effective_user.id)
    if profile.get("status") != "found":
        await message.reply_text("No clinic profile is saved yet. Send your full name and phone number in a message first.")
        return
    try:
        await asyncio.to_thread(log_event, actor_type="patient", actor_id=str(update.effective_user.id),
                  action="patient.profile_viewed", entity_type="patient",
                  entity_id=str(update.effective_user.id))
    except Exception:
        log.exception("AUDIT LOG ERROR for /profile")
    await message.reply_text(f"Clinic profile\nName: {profile['name']}\nPhone: {profile['phone']}")


async def reminder_loop(application):
    """Every few minutes: send a reminder to patients whose appointment is within REMINDER_HOURS."""
    await asyncio.sleep(20)
    while True:
        try:
            for r in await asyncio.to_thread(due_reminders):
                text = (
                    f"\u062a\u0630\u0643\u064a\u0631: \u0639\u0646\u062f\u0643 \u0645\u0639\u0627\u062f \u0641\u064a \u0627\u0644\u0639\u064a\u0627\u062f\u0629 {r['day']} \u0627\u0644\u0633\u0627\u0639\u0629 {r['slot']}. "
                    "\u0644\u0648 \u0645\u062d\u062a\u0627\u062c \u062a\u0644\u063a\u064a \u0623\u0648 \u062a\u063a\u064a\u0631 \u0627\u0644\u0645\u0639\u0627\u062f \u0627\u0643\u062a\u0628\u0644\u064a.\n"
                    f"Reminder: you have an appointment at the clinic on {r['day']} at {r['slot']}. "
                    "If you need to cancel or move it, just write to me."
                )
                try:
                    await application.bot.send_message(chat_id=int(r["user_id"]), text=text)
                    await asyncio.to_thread(mark_reminder_sent, r["booking_id"], r["day"], r["slot"])
                    log.info("reminder sent for booking %s", r["booking_id"])
                except Exception as reminder_error:
                    log.exception("REMINDER SEND ERROR (will retry)")
                    try:
                        await asyncio.to_thread(log_event, actor_type="system", actor_id="reminder_loop",
                                  action="reminder.delivery_failed", entity_type="appointment",
                                  entity_id=str(r["booking_id"]), status="failed",
                                  metadata={"error_type": type(reminder_error).__name__})
                    except Exception:
                        log.exception("AUDIT LOG ERROR for failed reminder")
        except Exception:
            log.exception("REMINDER LOOP ERROR")
        await asyncio.sleep(300)


async def _post_init(application):
    application.bot_data["reminder_task"] = asyncio.create_task(reminder_loop(application))


async def _post_shutdown(application):
    task = application.bot_data.get("reminder_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    await asyncio.to_thread(dispose_engine)


def main():
    config = load_config()
    try:
        if not check_database_connection():
            raise RuntimeError("PostgreSQL health check returned false")
    except Exception as error:
        raise RuntimeError(
            "Cannot start the bot: PostgreSQL is unavailable. Check DATABASE_URL "
            "and run Alembic migrations before starting."
        ) from error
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
    application = builder.post_init(_post_init).post_shutdown(_post_shutdown).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, llm_messages))
    application.add_handler(CommandHandler("reset", reset_conversation))
    application.add_handler(MessageHandler(~filters.TEXT & ~filters.COMMAND & ~filters.StatusUpdate.ALL, non_text_messages))
    application.add_handler(CommandHandler("name", set_user_name))
    application.add_handler(CommandHandler("profile", show_patient_profile))
    async def on_error(update, context):
        log.exception("Unhandled update error", exc_info=context.error)
        try:
            if update and getattr(update, "effective_message", None):
                await safe_reply(
                    update.effective_message,
                    "Sorry, something went wrong on our side. Please try again."
                )
        except Exception:
            log.exception("Could not send error message to user")

    application.add_error_handler(on_error)
    try:
        removed = cleanup_processed_updates(retention_days=30)
        log.info("Idempotency cleanup removed %d old update records", removed)
    except Exception:
        # Cleanup is housekeeping only; never disable duplicate protection if it fails.
        log.exception("Could not clean old Telegram update records")
    application.run_polling(bootstrap_retries=3)


if __name__ == "__main__":
    main()
