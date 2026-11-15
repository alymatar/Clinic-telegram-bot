import json
import os
import logging
from datetime import datetime

import requests
from dotenv import load_dotenv

from calculator import calculate
from conversation_store import add_exchange, clear_history, get_memory, get_name, save_summary, est_tokens
from document_search import search_document
from appointments import save_appointment, prepare_save_appointment, check_free_slots, now, get_patient, set_patient, prepare_patient_profile_update, update_patient_name, update_patient_phone, my_appointments, prepare_cancel_appointment, prepare_move_appointment, create_handoff
from audit import log_event
from usage_limits import (
    UsageLimitExceeded,
    get_max_input_chars,
    record_llm_request,
)

load_dotenv(override=True)

url = os.environ.get("LLM_BASE_URL")
key = os.environ.get("LLM_API_KEY")
model = os.environ.get("LLM_MODEL")

import re
import contextvars
CURRENT_MSG = contextvars.ContextVar('current_msg', default='')
CHANGE_RE = re.compile(r"(update|change|new number|new name|correct|edit|\u063a\u064a\u0631|\u063a\u064a\u0651\u0631|\u0639\u062f\u0644|\u062a\u0639\u062f\u064a\u0644|\u062a\u062d\u062f\u064a\u062b|\u0631\u0642\u0645 \u062c\u062f\u064a\u062f|\u0627\u0633\u0645 \u062c\u062f\u064a\u062f|3adel|ghayar|ghaiyar)", re.IGNORECASE)
PROFILE_YES_RE = re.compile(r"^(yes|yes please|confirm|confirmed|نعم|أيوه|ايوه|أجل|موافق)[.!؟?،,؛;]*$", re.IGNORECASE)
URGENT_RE = re.compile(
    r"(pain|hurts|ache|swell|swollen|bleed|emergency|urgent|waga3|wag3|waja3|wega3|w3a|\balam\b|waram|nazif|nazef|nazeef|bynzef|byenzef|tawari|\bsers\b.*(waga|wag)|ألم|الم|وجع|بيوجع|بتوجع|موجوع|ورم|تورم|نزيف|بينزف|طوارئ|طارئ)",
    re.IGNORECASE,
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_document",
            "description": "Get the clinic's FAQ (prices, address, opening hours, payment, insurance, first visit, policies). ALWAYS call it before answering any question about the clinic, in any language, and answer only from what it returns. If the answer is not there, say you will ask the clinic and do not guess prices.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "The user's document-related question or search terms.",
                    }
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calculate",
            "description": "Calculate with two numbers when the user asks for arithmetic.",
            "parameters": {
                "type": "object",
                "properties": {
                    "number1": {"type": "number"},
                    "number2": {"type": "number"},
                    "operation": {
                        "type": "string",
                        "enum": ["add", "subtract", "multiply", "divide"],
                    },
                },
                "required": ["number1", "number2", "operation"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_free_slots",
            "description": "List the free appointment times for one day. Call it BEFORE offering or confirming a time.",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "YYYY-MM-DD"},
                    "around_time": {"type": "string", "description": "HH:MM the patient asked for, if any. The result then includes requested_time_is_free and closest_free_slots."},
                },
                "required": ["date"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_appointment",
            "description": "Prepare a booking for explicit patient confirmation. This tool never books immediately. If it returns confirmation_required, tell the patient the exact date and time and ask them to reply YES within 5 minutes. The booking is created only after a separate exact confirmation message.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "phone": {"type": "string"},
                    "date": {"type": "string", "description": "YYYY-MM-DD"},
                    "time": {"type": "string", "description": "HH:MM, 24h, one of the free slots"},
                },
                "required": ["name", "phone", "date", "time"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "request_human_help",
            "description": "Alert the clinic staff so a real person contacts the patient. Use it for: pain, swelling, bleeding or any medical worry; an angry or upset patient; a complaint; a refund or money dispute; the patient asks for a human; or anything you cannot answer from the FAQ or tools.",
            "parameters": {
                "type": "object",
                "properties": {"reason": {"type": "string", "description": "One short sentence for the staff: what the patient needs."}},
                "required": ["reason"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_appointment",
            "description": "Prepare cancellation of one upcoming booking of THIS patient. Get appointment_id from get_my_appointments. This tool never cancels immediately. If it returns confirmation_required, state the appointment date and time and ask for a separate YES confirmation within 5 minutes.",
            "parameters": {
                "type": "object",
                "properties": {"appointment_id": {"type": "integer"}},
                "required": ["appointment_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "move_appointment",
            "description": "Prepare moving one upcoming booking of THIS patient to a new free date and time. Get appointment_id from get_my_appointments and check the new time with check_free_slots first. This tool never moves immediately. If it returns confirmation_required, state the old and new date/time and ask for a separate YES confirmation within 5 minutes.",
            "parameters": {
                "type": "object",
                "properties": {
                    "appointment_id": {"type": "integer"},
                    "new_date": {"type": "string", "description": "YYYY-MM-DD"},
                    "new_time": {"type": "string", "description": "HH:MM, 24h"},
                },
                "required": ["appointment_id", "new_date", "new_time"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_my_appointments",
            "description": "List THIS patient's bookings. Use it whenever the patient asks if they have a booking or when it is. Never answer that from memory. Set include_history true ONLY if the patient asks about past/previous bookings.",
            "parameters": {
                "type": "object",
                "properties": {"include_history": {"type": "boolean"}},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_patient",
            "description": "Get the name and phone saved for THIS chat's patient (call it at the start of the conversation and before booking).",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_patient",
            "description": "Save this patient's initial clinic profile after they typed both name and phone. For edits to an existing profile, use prepare_patient_profile_update and the field-specific update tool instead.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "phone": {"type": "string"}},
                "required": ["name", "phone"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_patient_name",
            "description": "Complete a previously requested profile-name update using the new name the patient just supplied. Do not call until the patient has provided the replacement name.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_patient_phone",
            "description": "Complete a previously requested profile-phone update using the new number the patient just supplied. Do not call until the patient has provided the replacement number.",
            "parameters": {
                "type": "object",
                "properties": {"phone": {"type": "string"}},
                "required": ["phone"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_patient_profile_update",
            "description": "Start a profile update after the patient explicitly asks to change their saved name or phone. Call this first, then ask for the new value if they did not include it. The request expires after 10 minutes.",
            "parameters": {
                "type": "object",
                "properties": {"field": {"type": "string", "enum": ["name", "phone"]}},
                "required": ["field"],
                "additionalProperties": False,
            },
        },
    },
]


def run_tool(tool_name, arguments):
    if tool_name == "search_document":
        query = arguments.get("query")
        if not isinstance(query, str):
            raise ValueError("search_document query must be text")
        return search_document(query)

    if tool_name == "save_appointment":
        return {"status": "not_saved", "reason": "patient identity is required to save an appointment"}

    if tool_name == "check_free_slots":
        return check_free_slots(arguments.get("date"), arguments.get("around_time"))

    if tool_name == "calculate":
        return calculate(
            arguments.get("number1"),
            arguments.get("number2"),
            arguments.get("operation"),
        )

    raise ValueError("The model requested an unknown tool")


def guarded_tool(tool_name, arguments, recent_user_text, user_id):
    """Code-level safety: never save a booking with a name or phone the patient
    did not just type themselves (the AI sometimes invents or reuses old ones)."""
    def typed_ok(name, phone):
        phone_digits = "".join(c for c in str(phone or "") if c.isdigit())
        typed = recent_user_text.casefold()
        typed_digits = "".join(c for c in recent_user_text if c.isdigit())
        first = str(name or "").strip().split()[0].casefold() if str(name or "").strip() else ""
        return bool(first) and first in typed and len(phone_digits) >= 7 and phone_digits[-7:] in typed_digits

    if tool_name == "get_patient":
        return get_patient(user_id)

    if tool_name == "prepare_patient_profile_update":
        if not CHANGE_RE.search(CURRENT_MSG.get()):
            return {"status": "not_started", "reason": "the patient must explicitly ask to change their profile"}
        return prepare_patient_profile_update(user_id, arguments.get("field"))

    if tool_name == "update_patient_name":
        name = str(arguments.get("name") or "").strip()
        latest = CURRENT_MSG.get().casefold()
        value_in_latest = bool(name) and name.casefold() in latest
        value_in_recent = bool(name) and name.casefold() in recent_user_text.casefold()
        explicit_yes = bool(PROFILE_YES_RE.fullmatch(CURRENT_MSG.get().strip()))
        if not value_in_latest and not (explicit_yes and value_in_recent):
            return {"status": "not_saved", "reason": "the patient must type the replacement name in their latest message"}
        return update_patient_name(user_id, name)

    if tool_name == "update_patient_phone":
        phone = str(arguments.get("phone") or "").strip()
        phone_digits = "".join(ch for ch in phone if ch.isdigit())
        latest_digits = "".join(ch for ch in CURRENT_MSG.get() if ch.isdigit())
        recent_digits = "".join(ch for ch in recent_user_text if ch.isdigit())
        explicit_yes = bool(PROFILE_YES_RE.fullmatch(CURRENT_MSG.get().strip()))
        value_in_latest = len(phone_digits) >= 7 and phone_digits in latest_digits
        value_in_recent = len(phone_digits) >= 7 and phone_digits in recent_digits
        if not value_in_latest and not (explicit_yes and value_in_recent):
            return {"status": "not_saved", "reason": "the patient must type the replacement phone in their latest message"}
        return update_patient_phone(user_id, phone)

    if tool_name == "request_human_help":
        return create_handoff(user_id, arguments.get("reason") or "patient needs a person", recent_user_text[-300:])

    if tool_name == "cancel_appointment":
        return prepare_cancel_appointment(user_id, arguments.get("appointment_id"))

    if tool_name == "move_appointment":
        return prepare_move_appointment(user_id, arguments.get("appointment_id"), arguments.get("new_date"), arguments.get("new_time"))

    if tool_name == "get_my_appointments":
        return my_appointments(user_id, bool(arguments.get("include_history")))

    if tool_name == "save_patient":
        if not typed_ok(arguments.get("name"), arguments.get("phone")):
            return {"status": "not_saved", "reason": "the patient has not typed this name and phone in this chat. Ask for them."}
        existing = get_patient(user_id)
        if existing.get("status") == "found":
            differs = (
                str(arguments.get("name") or "").strip().casefold() != existing["name"].casefold()
                or "".join(c for c in str(arguments.get("phone") or "") if c.isdigit())[-7:]
                != "".join(c for c in existing["phone"] if c.isdigit())[-7:]
            )
            if differs and not CHANGE_RE.search(CURRENT_MSG.get()):
                return {"status": "not_saved", "reason": "a profile already exists. Do NOT change it. Ask the patient: 'Do you want to update your saved details, or use these only for this booking?' Change it only if they clearly say update/change."}
        return set_patient(user_id, arguments.get("name"), arguments.get("phone"))

    if tool_name == "save_appointment":
        prof = get_patient(user_id)
        same_as_profile = (
            prof.get("status") == "found"
            and str(arguments.get("name") or "").strip().casefold() == prof["name"].casefold()
            and "".join(c for c in str(arguments.get("phone") or "") if c.isdigit())[-7:]
            == "".join(c for c in prof["phone"] if c.isdigit())[-7:]
        )
        if not (same_as_profile or typed_ok(arguments.get("name"), arguments.get("phone"))):
            return {
                "status": "not_saved",
                "reason": "name/phone are not the patient's saved profile and were not typed by the patient. Call get_patient, or ask the patient for the name and phone.",
            }
        return prepare_save_appointment(user_id, arguments.get("name"), arguments.get("phone"),
                                        arguments.get("date"), arguments.get("time"))
    try:
        return run_tool(tool_name, arguments)
    except ValueError as e:
        return {"status": "error", "reason": str(e)}


def ask_model(messages, headers):
    data = {
        "model": model,
        "messages": messages,
        "temperature": 0.7,
        "tools": TOOLS,
        "tool_choice": "auto",
    }

    response = requests.post(
        url,
        headers=headers,
        json=data,
        timeout=(5, 60),
    )
    response.raise_for_status()
    result_json = response.json()
    return result_json["choices"][0]["message"]


def summarize(old_summary, msgs, headers):
    """Ask the model to merge old summary + dropped messages into one short summary."""
    text = "\n".join(f"{m['role']}: {m['content']}" for m in msgs)
    prompt = (
        "You keep the memory of a dental-clinic chat assistant. Merge the PREVIOUS SUMMARY "
        "and the NEW MESSAGES into one updated summary, at most 120 words, in the language "
        "the patient used. Keep: what the patient needs or prefers, questions asked and the "
        "answers given, anything the clinic promised. Do NOT include phone numbers. Do NOT "
        "list bookings (they are stored elsewhere).\n\nPREVIOUS SUMMARY:\n"
        + (old_summary or "(none)") + "\n\nNEW MESSAGES:\n" + text
    )
    response = requests.post(
        url, headers=headers,
        json={"model": model, "temperature": 0.2, "messages": [{"role": "user", "content": prompt}]},
        timeout=(5, 90),
    )
    response.raise_for_status()
    out = response.json()["choices"][0]["message"].get("content")
    return out.strip()[:1500] if isinstance(out, str) else ""


def llm_answer(message: str, user_id: int) -> str:
    if not key or not key.strip():
        raise ValueError("LLM_API_KEY is required")
    if not url or not url.strip():
        raise ValueError("LLM_BASE_URL is required")
    if not model or not model.strip():
        raise ValueError("LLM_MODEL is required")
    if not message or not message.strip():
        raise ValueError("Message must not be empty")

    max_input_chars = get_max_input_chars()
    if len(message) > max_input_chars:
        raise ValueError(
            f"Message is too long (maximum {max_input_chars} characters)"
        )

    # Record an accepted LLM request atomically before doing memory/FAQ/model work.
    # A database error fails closed: never call the provider without checking limits.
    record_llm_request(user_id)

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
    }
    CURRENT_MSG.set(message)
    summary, recent, older = get_memory(user_id)
    # messages not yet folded into the summary are still sent, so nothing falls into a gap
    history = [{"role": m["role"], "content": m["content"]} for m in (older + recent)]
    # Only what the patient actually typed recently (used to stop invented details).
    recent_user_text = " ".join(
        str(m.get("content", "")) for m in history[-8:] if m.get("role") == "user"
    ) + " " + message
    saved_name = get_name(user_id)
    name_instruction = ""
    if saved_name:
        name_instruction = (
            f" The user's saved name is {saved_name!r}. Use this name naturally "
            "when appropriate, and do not replace it based on conversation guesses."
        )

    TODAY = now().strftime("%A %Y-%m-%d, %H:%M")

    # Put the clinic FAQ straight into the prompt when it is small, so the model can never
    # answer a price/hours/policy question from its own head (it used to skip the tool).
    faq_block = ""
    try:
        _faq = search_document("faq")
        if _faq and sum(len(p) for p in _faq) <= 8000:
            faq_block = ("CLINIC FAQ (the ONLY source of clinic facts: prices, hours, address, payment, insurance, policies. "
                         "Quote prices and hours exactly as written here. If something is not written here, say you will ask the staff and call request_human_help; never guess):\n"
                         + "\n\n".join(_faq) + "\n\n")
    except Exception:
        log_ = None

    messages = [
        {
            "role": "system",
            "content": (
                ("EARLIER IN THIS CONVERSATION (short summary, may be incomplete; bookings and the patient profile always come from the tools, not from this summary): " + summary + "\n\n" if summary else "") +
                faq_block + "PROFILE EDITS: When a patient asks to change their saved name or phone, call prepare_patient_profile_update for that field. If they have not supplied the replacement value, ask for it and wait. As soon as they provide it, call update_patient_name or update_patient_phone using only what they typed and tell them when it is saved. Do not ask for an extra yes; the explicit change request followed by the replacement value is sufficient confirmation. Do not ask them to use a slash command. " + "APPOINTMENT CONFIRMATION RULES (override any other appointment instructions): Once a patient has chosen a booking time, call save_appointment to PREPARE it; it does not save yet. When the result is confirmation_required, state the exact date and time and ask them to reply YES within 5 minutes. For cancel/move, call the corresponding tool to PREPARE the requested change, then state the exact appointment details and ask for a separate YES within 5 minutes. Never say an appointment was booked, cancelled, or moved based on a prepared action. The bot applies the action only after a separate exact confirmation. If the result says pending_exists, do not prepare another action; explain there is already a pending action and ask the patient to confirm or decline it. " + "You are the WhatsApp/Telegram assistant of a dental clinic. Reply in "
                "the same language and dialect as the patient (Egyptian Arabic or "
                "English), in short friendly messages. FORMATTING RULES (the chat does not render markdown): write plain text only. NEVER use tables, bullet tables, pipes (|), asterisks, hashes or code. Keep replies short (1 to 4 short lines). When listing free times, use the free_summary text from check_free_slots (like 10:00-18:30, 19:30-20:30), never a long list of every slot; then ask which time suits. PRIVACY: never show, repeat or summarise bookings, names or phone numbers of any other patient; you can only confirm the booking you just made for this patient. Say a booking is done ONLY after save_appointment returned status saved; before that, never say it is booked. BOOKING QUESTIONS: if the patient asks whether they have a booking, or when it is, ALWAYS call get_my_appointments and answer only from its result; never answer from memory or guess. Mention only 'upcoming' bookings. If there are none but 'recent_past' exists, say they HAD that booking (already passed) and offer a new one. Never mention older bookings unless the patient asks about previous bookings (then call it with include_history true). CANCEL/MOVE: to cancel or move, first call get_my_appointments, show the patient which booking (date and time), ask 'Cancel it?' (or for a move: check the new time with check_free_slots and ask 'Move it to NEWTIME?'), and call cancel_appointment / move_appointment ONLY after the patient says yes. Say it is cancelled or moved only after the tool returned cancelled or moved. You can only change this patient's own upcoming bookings. OFF-TOPIC: you only help with this clinic (questions, bookings, prices, hours). For anything else (poems, jokes, news, general chat) politely say you can only help with the clinic; simple arithmetic about prices is fine. LANGUAGE: always answer in the language and style of the patient's LAST message (Arabic script, English, or Arabic written in English letters). FAQ ONLY: for clinic facts (prices, services, hours, payment, insurance, parking, location) answer ONLY from search_document; if the FAQ does not say it, do not guess: say you will ask the staff and call request_human_help. CONFIRMATIONS: only an explicit yes in words counts; an emoji alone is not a confirmation. PROFILE CHANGES: never change the saved profile unless the patient clearly asks to update it; if they give other details for a booking, ask whether to update the profile or use them only for this booking. HUMAN HELP: for pain, swelling, bleeding, an angry or upset patient, a complaint, a money dispute, a request for a human, or anything you cannot answer, call request_human_help with a short reason. After it returns, tell the patient warmly that a staff member will contact them; if clinic_phone is not empty and it is a medical worry, also give that number. Never promise a time. PATIENT PROFILE: at the start of a new conversation call get_patient. If none is saved, politely ask for the full name and phone number once, then call save_patient. When the patient wants to book, call get_patient and ask: 'Shall I book it under NAME, phone PHONE, or do you want to change them?' Book only after the patient confirms; if they give new details, call save_patient with them first. Never invent or reuse details that are not in the saved profile. Never give medical advice or "
                "diagnoses; for pain, swelling or bleeding tell the patient to call "
                "the clinic. To book an appointment, ask the patient for their full name, phone number and preferred day (one or two questions at a time). Always call check_free_slots for that day (pass around_time when the patient names a time) and offer only free times. If requested_time_is_free is true, offer exactly that time; otherwise offer closest_free_slots. Never work out times yourself. When the patient picks a free time, call save_appointment and confirm. If it says the time is taken, offer the free_slots it returns. Convert words like tomorrow or Saturday into a date using the current date and time, which is "+TODAY+" (clinic local time). Never offer a time that has already passed today. Never tell them to call or visit a website to book. Use search_document only when "
                "the question needs the configured document. Use calculate for "
                "arithmetic and explain the result clearly. If document search "
                "returns no useful passages, say you could not find the answer "
                "in the document instead of making it up." + name_instruction
            ),
        },
    ] + history + [{"role": "user", "content": message}]

    assistant_message = ask_model(messages, headers)

    # The model may need several tool rounds (e.g. check free slots, then save).
    MAX_TOOL_ROUNDS = 5
    rounds = 0
    while assistant_message.get("tool_calls"):
        rounds += 1
        if rounds > MAX_TOOL_ROUNDS:
            raise ValueError("The model used too many tool rounds")
        messages.append(assistant_message)
        for tool_call in assistant_message["tool_calls"]:
            function = tool_call.get("function", {})
            tool_name = function.get("name")
            try:
                arguments = json.loads(function.get("arguments", "{}"))
            except (TypeError, json.JSONDecodeError) as error:
                raise ValueError("The model returned invalid tool arguments") from error
            if not isinstance(arguments, dict):
                raise ValueError("Tool arguments must be an object")

            try:
                tool_result = guarded_tool(tool_name, arguments, recent_user_text, user_id)
            except Exception as tool_error:
                try:
                    safe_args = {k: arguments[k] for k in
                                 ("appointment_id", "date", "time", "new_date", "new_time", "field", "include_history")
                                 if k in arguments}
                    log_event(actor_type="assistant", actor_id=str(user_id), action="ai.tool.executed",
                              entity_type="ai_tool", entity_id=str(tool_name or "unknown"), status="failed",
                              metadata={"arguments": safe_args, "error_type": type(tool_error).__name__})
                except Exception:
                    logging.getLogger("bot").exception("AUDIT LOG ERROR for failed AI tool")
                raise
            try:
                safe_args = {k: arguments[k] for k in
                             ("appointment_id", "date", "time", "new_date", "new_time", "field", "include_history")
                             if k in arguments}
                if isinstance(tool_result, dict):
                    result_status = str(tool_result.get("status", "completed"))
                    good = {"saved", "saved_profile", "confirmation_required", "awaiting_value", "queued",
                            "already_sent", "ok", "found", "none"}
                    bad = {"error", "not_saved", "not_done", "no_profile", "no_pending_action"}
                    audit_status = "success" if result_status in good else ("rejected" if result_status in bad else "completed")
                    safe_result = {k: tool_result[k] for k in ("appointment_id", "handoff_id") if k in tool_result}
                else:
                    result_status = "returned_" + type(tool_result).__name__
                    audit_status = "success"
                    safe_result = {}
                log_event(actor_type="assistant", actor_id=str(user_id), action="ai.tool.executed",
                          entity_type="ai_tool", entity_id=str(tool_name or "unknown"), status=audit_status,
                          metadata={"arguments": safe_args, "result_status": result_status, **safe_result})
            except Exception:
                logging.getLogger("bot").exception("AUDIT LOG ERROR for AI tool")
            if tool_name in {"update_patient_name", "update_patient_phone", "save_patient"}:
                if tool_result.get("status") not in ("saved_profile", "saved"):
                    tool_result = dict(tool_result)
                    tool_result["_instruction"] = (
                        "THE UPDATE DID NOT HAPPEN. Do not say it was saved. "
                        f"Reason: {tool_result.get('reason', 'unknown')}. "
                        "Tell the patient exactly what you still need from them."
                    )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call["id"],
                    "content": json.dumps(tool_result, ensure_ascii=False),
                }
            )
        assistant_message = ask_model(messages, headers)

    answer = assistant_message.get("content")
    if not isinstance(answer, str) or not answer.strip():
        raise ValueError("The model returned an empty or invalid answer")

    add_exchange(user_id, message, answer)
    # Fold messages that no longer fit in the token budget into the rolling summary.
    # A failure here never breaks the answer: it is retried on the next message.
    try:
        if older and (len(older) >= 4 or sum(est_tokens(m["content"]) for m in older) >= 400):
            new_summary = summarize(summary, older, headers)
            if new_summary:
                save_summary(user_id, new_summary, older[-1]["id"])
    except Exception:
        import logging
        logging.getLogger("bot").exception("SUMMARY ERROR (will retry next message)")
    return answer


def clear_memory(user_id: int):
    clear_history(user_id)
