"""Run and optionally save a text-only attempt without touching bookings."""

from typing import TypedDict
from uuid import UUID, uuid4

from .calling import MENU, CallInput, Language, MenuIntent, interpret_response
from .decision import TIME_WITHDRAWAL, explicit_cancellation, latest_requested_date
from .extraction import SAME_DAY, extract_details
from .storage import CallAuditConflict, mongo_call_runs, postgres_connection, record_call_response, save_call_run

REPLIES = {
    "urgent": ("Stop using the appliance and keep away from it. If there is smoke, fire, or immediate danger, "
               "get to safety and contact local emergency services. I’m flagging this for urgent human review.",
               "उपकरण का इस्तेमाल बंद करें और उससे दूर रहें। धुआँ, आग या तुरंत खतरा हो तो सुरक्षित जगह जाएँ "
               "और स्थानीय आपातकालीन सेवाओं से संपर्क करें। यह मामला तुरंत मानव समीक्षा के लिए चिह्नित है।"),
    "opt_out": ("I have noted your request to stop future calls.", "मैंने आगे से कॉल न करने का आपका अनुरोध दर्ज किया है।"),
    "model_error": ("I could not reliably capture your reply. I’m flagging it for human review.",
                    "मैं आपका जवाब भरोसेमंद तरीके से दर्ज नहीं कर पाया। यह मानव समीक्षा के लिए चिह्नित है।"),
    "invalid_key": ("I couldn’t get a valid menu choice. I’m flagging this for review.",
                    "मेनू का सही विकल्प नहीं मिला। यह मामला समीक्षा के लिए चिह्नित है।"),
    "cancel": ("I have noted your request to cancel the visit.", "मैंने विज़िट रद्द करने का अनुरोध दर्ज किया है।"),
    "question": ("I have noted your question for follow-up.", "मैंने आपका सवाल आगे की बातचीत के लिए दर्ज किया है।"),
    "captured": ("Thank you. I’ve noted those details.", "धन्यवाद। मैंने ये जानकारी दर्ज कर ली है।"),
}
QUESTIONS = {
    "appliance_problem": ("What is wrong with the appliance?", "उपकरण में क्या समस्या है?"),
    "landmark": ("What is a nearby landmark?", "पास में कौन-सी पहचान वाली जगह है?"),
    "preferred_time_text": ("What exact time on the original service day works for you?", "तय सेवा वाले दिन कौन-सा निश्चित समय ठीक रहेगा?"),
    "visit_intent": ("Would you like to keep, cancel, or reschedule the visit?", "आप विज़िट रखना, रद्द करना या उसका समय बदलना चाहते हैं?"),
    "service_day": ("I can only move the time on the original service day. Would a time that day work?",
                    "मैं केवल तय सेवा वाले दिन का समय बदल सकता हूँ। क्या उस दिन कोई समय ठीक रहेगा?"),
}


class Conversation(TypedDict, total=False):
    attempt_id: str
    language: Language
    responses: list[str | None]
    cursor: int
    turn: CallInput
    event_id: str
    transcript: list[dict]
    extractions: list[dict]
    decisions: list[dict]
    handoff: dict
    menu_intent: MenuIntent | None
    invalid_keys: int
    supplied_fields: list[str]
    asked_fields: list[str]
    availability_unresolved: bool
    stop: bool


def start_call(language):
    return {"cursor": 0, "transcript": [{"speaker": "agent", "text": MENU[language]}],
            "extractions": [], "decisions": [], "handoff": {"required": False}}


def calling_turn(state: Conversation):
    cursor = state["cursor"]
    language = state["language"]
    expecting_key = not state.get("menu_intent") and not state["extractions"]
    turn = interpret_response(state["responses"][cursor], language=language, expecting_key=expecting_key)
    event_id = str(uuid4())
    transcript = [*state["transcript"], {"speaker": "customer", "event_id": event_id, "text": turn["raw"],
                                       "kind": turn["kind"], "outcome": turn["outcome"]}]
    update = {"cursor": cursor + 1, "turn": turn, "event_id": event_id, "transcript": transcript, "stop": False}
    if turn["kind"] == "text":
        return update
    outcome, reply = turn["outcome"], turn["reply"]
    if turn["kind"] == "key":
        update["menu_intent"] = outcome
    if turn["kind"] == "invalid_key":
        update["invalid_keys"] = state.get("invalid_keys", 0) + 1
        if update["invalid_keys"] == 2:
            update["handoff"] = {"required": True, "reason": "invalid_key", "priority": "normal"}
            reply = REPLIES["invalid_key"][0 if language == "en" else 1]
            update["stop"] = True
    update["stop"] |= outcome in {"no_answer", "cancel"}
    if not any(item["opt_out"] for item in state["extractions"]):
        update["transcript"] = [*transcript, {"speaker": "agent", "text": reply}]
    update["decisions"] = [*state["decisions"], {"event_id": event_id, "outcome": outcome}]
    return update


def detail_turn(state: Conversation, extractor=None):
    rescheduling = state.get("menu_intent") == "reschedule" or any(
        item["move_requested"] for item in state["extractions"]
    )
    intent = state.get("menu_intent") or ("reschedule" if rescheduling else None)
    result = extract_details(state["turn"]["raw"], menu_intent=intent, extractor=extractor)
    locale = 0 if state["language"] == "en" else 1
    handoff, stop = state["handoff"], False
    known = set(state.get("supplied_fields", []))
    asked = set(state.get("asked_fields", []))
    unresolved = state.get("availability_unresolved", False)
    if result["availability"] == "unavailable":
        unresolved = result["intent"] not in {"cancel", "reschedule"}
    elif result["availability"] == "available" or result["intent"] == "reschedule":
        unresolved = False

    if result["requires_human"]:
        if result["urgent"] or handoff.get("priority") != "urgent":
            handoff = {"required": True, "reason": "urgent" if result["urgent"] else result["extraction_error"],
                       "priority": "urgent" if result["urgent"] else "normal"}
        outcome = "urgent" if result["urgent"] else "opt_out" if result["opt_out"] else "model_error"
        reply, stop = REPLIES[outcome][locale], True
    elif result["opt_out"] or result["intent"] in {"cancel", "question"} or explicit_cancellation(result["raw_message"].casefold().strip()):
        outcome = "opt_out" if result["opt_out"] else "question" if result["intent"] == "question" else "cancel"
        reply, stop = REPLIES[outcome][locale], outcome != "question"
    else:
        known.update(field for field in ("appliance_problem", "landmark") if result[field])
        if TIME_WITHDRAWAL.search(result["raw_message"].casefold()):
            known.discard("preferred_time_text")
        elif result["time_precision"] == "explicit":
            known.add("preferred_time_text")
        elif result["time_precision"] == "ambiguous":
            known.discard("preferred_time_text")
        missing = [field for field in result["clarification_fields"] if field not in known]
        if result["confirmation_conflict"] or unresolved:
            missing = ["visit_intent"]
        elif rescheduling or result["move_requested"]:
            date = latest_requested_date([*state["extractions"], result])
            if date and date.casefold() not in SAME_DAY:
                missing = ["service_day"]
            else:
                missing = [field for field in ("appliance_problem", "landmark", "preferred_time_text")
                           if field not in known]
        outcome = "clarify" if missing else "captured"
        new_questions = [field for field in missing if field not in asked]
        asked.update(new_questions)
        reply = " ".join(QUESTIONS[field][locale] for field in new_questions) or REPLIES["captured"][locale]

    event_id = state["event_id"]
    transcript = state["transcript"]
    if result["urgent"] or not any(item["opt_out"] for item in state["extractions"]):
        transcript = [*transcript, {"speaker": "agent", "text": reply}]
    return {"transcript": transcript, "extractions": [*state["extractions"], {"event_id": event_id, **result}],
            "decisions": [*state["decisions"], {"event_id": event_id, "outcome": outcome}],
            "handoff": handoff, "supplied_fields": sorted(known), "asked_fields": sorted(asked),
            "availability_unresolved": unresolved, "stop": stop}


def simulate_call(responses, *, language: Language = "en", extractor=None):
    state = {**start_call(language), "language": language, "responses": list(responses), "attempt_id": str(uuid4())}
    while state["cursor"] < len(state["responses"]):
        state.update(calling_turn(state))
        if state["turn"]["kind"] == "text":
            state.update(detail_turn(state, extractor))
        if state["stop"]:
            break
    return {key: state[key] for key in ("attempt_id", "transcript", "extractions", "decisions", "handoff")}


def record_attempt_events(conn, visit_id, attempt_id, transcript):
    for turn in transcript:
        if turn["speaker"] == "customer":
            keypad = turn["text"] if turn["kind"] in {"key", "invalid_key"} else None
            record_call_response(conn, UUID(turn["event_id"]), attempt_id, visit_id, turn["kind"],
                                 keypad_value=keypad, reason=turn["outcome"])


def save_attempt(visit_id, attempt):
    """Save events and transcript independently. Report failures without leaking driver diagnostics."""
    attempt_id = UUID(attempt["attempt_id"])
    failures = []
    try:
        with postgres_connection() as conn, conn.transaction():
            record_attempt_events(conn, visit_id, attempt_id, attempt["transcript"])
    except CallAuditConflict:
        return ["PostgreSQL call event ID conflicts with an existing response"]
    except Exception:
        failures.append("PostgreSQL call event write failed")
    try:
        with mongo_call_runs() as collection:
            save_call_run(collection, attempt_id, visit_id, transcript=attempt["transcript"],
                          extractions=attempt["extractions"], decisions=attempt["decisions"], handoff=attempt["handoff"])
    except CallAuditConflict:
        failures.append("MongoDB call attempt ID conflicts with an existing snapshot")
    except Exception:
        failures.append("MongoDB call transcript write failed")
    return failures
