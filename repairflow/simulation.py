"""Run and optionally save a text-only attempt without touching bookings."""

from uuid import UUID, uuid4

from .calling import MENU, Language, interpret_response
from .extraction import extract_details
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
    "preferred_time_text": ("What exact time would you prefer?", "आप किस समय विज़िट चाहते हैं?"),
    "visit_intent": ("Would you like to cancel or reschedule the visit?", "आप विज़िट रद्द करना चाहते हैं या समय बदलना चाहते हैं?"),
}


def simulate_call(responses, *, language: Language = "en", extractor=None):
    transcript = [{"speaker": "agent", "text": MENU[language]}]
    extractions = []
    decisions = []
    handoff = {"required": False}
    menu_intent = None
    expecting_key = True
    invalid_keys = 0
    locale = 0 if language == "en" else 1
    supplied_fields = set()
    availability_unresolved = False
    for raw in responses:
        turn = interpret_response(raw, language=language, expecting_key=expecting_key)
        event_id = str(uuid4())
        transcript.append({"speaker": "customer", "event_id": event_id, "text": turn["raw"],
                           "kind": turn["kind"], "outcome": turn["outcome"]})
        outcome, reply = turn["outcome"], turn["reply"]
        stop = outcome in {"no_answer", "cancel"}
        if turn["kind"] == "key" and not stop:
            menu_intent = outcome
            expecting_key = False
        elif turn["kind"] == "invalid_key":
            invalid_keys += 1
            if invalid_keys == 2:
                handoff = {"required": True, "reason": "invalid_key", "priority": "normal"}
                reply = REPLIES["invalid_key"][locale]
                stop = True
        elif turn["kind"] == "text":
            expecting_key = False
            result = extract_details(raw, menu_intent=menu_intent, extractor=extractor)
            extractions.append({"event_id": event_id, **result})
            if result["availability"] == "unavailable":
                availability_unresolved = result["intent"] not in {"cancel", "reschedule"}
            elif result["availability"] == "available" or result["intent"] == "reschedule":
                availability_unresolved = False

            if result["requires_human"]:
                reason = "urgent" if result["urgent"] else result["extraction_error"]
                handoff = {"required": True, "reason": reason, "priority": "urgent" if result["urgent"] else "normal"}
                outcome = "urgent" if result["urgent"] else "model_error"
                if result["opt_out"] and not result["urgent"]:
                    outcome = "opt_out"
                reply = REPLIES[outcome][locale]
                stop = True
            elif result["opt_out"]:
                outcome, reply, stop = "opt_out", REPLIES["opt_out"][locale], True
            elif result["intent"] in {"cancel", "question"}:
                outcome = result["intent"]
                reply = REPLIES[outcome][locale]
                stop = outcome != "question"
            else:
                supplied_fields.update(field for field in ("appliance_problem", "landmark") if result[field])
                if result["time_precision"] == "explicit":
                    supplied_fields.add("preferred_time_text")
                elif result["time_precision"] == "ambiguous":
                    supplied_fields.discard("preferred_time_text")
                missing = [field for field in result["clarification_fields"] if field not in supplied_fields]
                if availability_unresolved and "visit_intent" not in missing:
                    missing.append("visit_intent")
                if missing:
                    outcome = "clarify"
                    reply = " ".join(QUESTIONS[field][locale] for field in missing)
                else:
                    outcome, reply = "captured", REPLIES["captured"][locale]
        decisions.append({"event_id": event_id, "outcome": outcome})
        transcript.append({"speaker": "agent", "text": reply})
        if stop:
            break
    return {"attempt_id": str(uuid4()), "transcript": transcript, "extractions": extractions,
            "decisions": decisions, "handoff": handoff}


def save_attempt(visit_id, attempt):
    """Save events and transcript independently. Report failures without leaking driver diagnostics."""
    attempt_id = UUID(attempt["attempt_id"])
    failures = []
    try:
        with postgres_connection() as conn, conn.transaction():
            for turn in attempt["transcript"]:
                if turn["speaker"] == "customer":
                    keypad = turn["text"] if turn["kind"] in {"key", "invalid_key"} else None
                    record_call_response(conn, UUID(turn["event_id"]), attempt_id, visit_id, turn["kind"],
                                         keypad_value=keypad, reason=turn["outcome"])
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
