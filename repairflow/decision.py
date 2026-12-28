"""Deterministic booking decisions for one completed call."""

import re
from typing import NotRequired, TypedDict
from unicodedata import normalize

from .extraction import CLOCK, OPT_OUT, QUALIFIER, SAME_DAY
from .knowledge import FaqResult
from .scheduling import available_slots, cancel_visit, confirm_visit, hold_for_review, record_opt_out, reschedule_visit
from .storage import has_pending_urgent_review

CANCEL = re.compile(
    r"^(?:please\s+|i (?:want|would like) to\s+)?cancel(?:[.!]*$| (?:my|the|tomorrow['’]s) (?:visit|appointment)\b)"
    r"|^(?:कल की |मेरी )?विज़िट रद्द कर (?:दीजिए|दो)|^(?:meri |kal ki )?visit cancel kar (?:do|dijiye)\b"
)
CONDITIONAL = re.compile(r"\b(?:if|unless|maybe|might|consider|shayad)\b|अगर|यदि|शायद")
CANCEL_WITHDRAWAL = re.compile(
    r"\b(?:do not|don['’]t|never|will not|won['’]t) cancel\b|\bkeep (?:my|the|our) (?:visit|appointment)\b"
    r"|रद्द (?:मत|न) कर|cancel mat kar"
)
CLAUSE_BREAK = re.compile(r"[.!;।,]|\s+(?:and|but|और|aur)\s+")
CONFIRM = re.compile(r"^(?:yes[, .]+)?i confirm\b|^(?:yes[, .]+)?please confirm\b|विज़िट पक्की करत|\bvisit confirm kar\b")
EXISTING = re.compile(r"\b(?:same|original|existing) (?:slot|time)\b|उसी समय|\busi time\b")
OTHER_TIME = re.compile(
    r"\b(?:today|day after tomorrow|next (?:week|month)|monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"not at|not \d|can['’]t do|cannot do|instead of|except|avoid|technician \d|parson)\b|परसों|अगले हफ्ते|आज"
)
TIME_REQUEST = re.compile(
    r"\b(?:come at|visit at|prefer(?:red)? (?:time|slot)|i prefer|reschedule (?:to|for)|\d\s*(?:am|pm) works)\b"
    r"|बजे (?:आइए|आना|की विज़िट पक्की)|समय बदल|\bbaje (?:aaiye|aana)\b|\btime badal\b"
)
TIME_WITHDRAWAL = re.compile(r"\b(?:that time (?:won['’]t|doesn['’]t) work|can['’]t make (?:it|that time|the appointment))\b")
QUESTION = re.compile(r"^(?:please tell me\b|how\b|what\b|which\b|when\b|do you\b|is there\b)|[?？]|कितन[ाीे]|क्या|कौन|\b(?:kitna|kitni|kya|kaun)\b")


class Decision(TypedDict):
    outcome: str
    reason: str
    promoted_visit_id: NotRequired[int | None]
    slot_id: NotRequired[int]
    faq: NotRequired[FaqResult]
    opted_out: NotRequired[bool]
    requested_date_text: NotRequired[str]


def latest_requested_date(details):
    return next((item["requested_date_text"] for item in reversed(details) if item["requested_date_text"]), None)


def slot_hour(phrase):
    clock = phrase.casefold().strip().removeprefix("at ").rstrip(".।")
    if not CLOCK.fullmatch(clock):
        return None
    digits = re.search(r"(\d{1,2})(?::(\d{2}))?", clock)
    hour, minutes = int(digits[1]), digits[2]
    if minutes and int(minutes) != 0:
        return None
    if re.search(r"p\.?m|दोपहर|शाम|dopahar|shaam", clock):
        return hour % 12 + 12
    if re.search(r"a\.?m|सुबह|subah", clock):
        return hour % 12
    return hour


def load_visit(conn, visit_id, *, lock=False):
    if lock:
        # After waiting for another move, read the joined slot in a fresh statement snapshot.
        conn.execute("""SELECT v.id FROM visits v JOIN customers c ON c.id = v.customer_id
                        WHERE v.id = %s FOR NO KEY UPDATE OF v, c""", (visit_id,)).fetchone()
    return conn.execute(
        """SELECT v.status, v.customer_id, v.slot_id, v.service_date, s.start_hour, c.opted_out_at,
                  v.xmin::text AS version
           FROM visits v JOIN customers c ON c.id = v.customer_id
           JOIN technician_slots s ON s.id = v.slot_id WHERE v.id = %s""", (visit_id,)
    ).fetchone()


def explicit_cancellation(text):
    if "?" in text or CONDITIONAL.search(text) or CANCEL_WITHDRAWAL.search(text):
        return False
    return any(CANCEL.search(clause.strip()) for clause in CLAUSE_BREAK.split(text))


def faq_turn(state):
    details = state["extractions"]
    if state["turn"]["kind"] != "text" or not details or state.get("availability_unresolved"):
        return None
    if any(d["urgent"] or d["opt_out"] or d["confirmation_conflict"] or d["extraction_error"] for d in details):
        return None
    latest = details[-1]
    raw = normalize("NFC", latest["raw_message"]).strip().casefold()
    if latest["intent"] == "question" or QUESTION.search(raw):
        return latest
    return None


def decide(conn, state, visit):
    visit_id = state["visit_id"]
    details = state["extractions"]
    handoff = {"required": False}

    def result(outcome, reason, **extra):
        return {"outcome": outcome, "reason": reason, **extra}, handoff

    def review(reason, outcome="human_review", priority="normal", **extra):
        hold_for_review(conn, visit_id, reason)
        handoff.update(required=True, reason=reason, priority=priority)
        return result(outcome, reason, **extra)

    if state.get("preflight") == "visit_not_found" or visit is None:
        return result("visit_not_found", "The visit could not be found in the demo database.")
    if state.get("preflight") == "opted_out":
        return result("contact_suppressed", "Automated contact was stopped because the customer opted out.")
    messages = [normalize("NFC", item["raw_message"]).casefold().strip() for item in details]
    opted_out = any(OPT_OUT.search(message) for message in messages)
    if opted_out:
        record_opt_out(conn, visit["customer_id"])
    if any(item["urgent"] for item in details):
        return review("The customer reported a potentially dangerous appliance issue.", priority="urgent", opted_out=opted_out)
    if visit["opted_out_at"] is not None:
        return result("contact_suppressed", "Automated contact was stopped because the customer opted out.")
    if state.get("preflight") == "already_cancelled" or visit["status"] == "cancelled":
        return result("already_cancelled", "The visit was already cancelled.", opted_out=opted_out)

    last = state["turn"]
    unanswered = last["kind"] in {"invalid_key", "no_answer"}
    if unanswered and not details and not state.get("menu_intent"):
        if state["handoff"].get("required"):
            handoff.update(required=True, reason="Two invalid keypad responses.", priority="normal")
        return result(last["outcome"], "No valid response was received. The booking was left as it was.")

    latest = details[-1] if details and last["kind"] == "text" else None
    text = messages[-1] if latest else ""
    keypad_cancel = last["kind"] == "key" and last["outcome"] == "cancel"
    text_cancel = explicit_cancellation(text)
    if not text_cancel and OPT_OUT.fullmatch(text.strip(" .!।").removeprefix("please ")):
        customer_turns = [turn for turn in state["transcript"] if turn["speaker"] == "customer"]
        if len(customer_turns) >= 2:
            previous = customer_turns[-2]
            text_cancel = previous["outcome"] == "cancel" or (
                previous["kind"] == "text" and explicit_cancellation(messages[-2])
            )

    withdrawn_time = False
    for message, item in zip(messages, details):
        if TIME_WITHDRAWAL.search(message):
            withdrawn_time = True
        elif item["time_precision"] == "explicit":
            withdrawn_time = False
    contradicts = withdrawn_time or any(item["confirmation_conflict"] for item in details) or any(
        explicit_cancellation(m) and any(CONFIRM.search(c.strip()) for c in CLAUSE_BREAK.split(m)) for m in messages
    )
    cancel_withdrawn = any(CANCEL_WITHDRAWAL.search(m) for m in messages) and (
        state.get("menu_intent") == "cancel" or any(CANCEL.search(m) for m in messages)
    )
    if visit["version"] != state.get("visit_version"):
        handoff.update(required=True, reason="The booking changed during this call. Review the current reservation.", priority="normal")
        return result("booking_changed", handoff["reason"], opted_out=opted_out)
    if contradicts or cancel_withdrawn:
        return review("The customer gave conflicting instructions. Please clarify whether to keep, cancel, or move the visit.",
                      "clarification_required", opted_out=opted_out)
    requested_date = latest_requested_date(details)
    if (requested_date and requested_date.casefold() not in SAME_DAY and not (keypad_cancel or text_cancel or opted_out)
            and (state.get("menu_intent") == "reschedule" or any(item["move_requested"] for item in details))):
        return review("Only time changes on the original service day are supported. Your reservation is still held.",
                      "clarification_required", requested_date_text=requested_date)
    if any(item["extraction_error"] or (item["opt_out"] and not opted_out) for item in details):
        return review("A customer reply could not be verified safely and needs human review.", opted_out=opted_out)
    if faq := state.get("faq"):
        if faq["outcome"] == "answered":
            return result("faq_answered", "The answer is backed by a verified mock knowledge entry.", faq=faq)
        reason = f"The FAQ question needs human assistance ({faq['abstention_reason']})."
        handoff.update(required=True, reason=reason, priority="normal")
        return result("faq_abstained", reason, faq=faq)
    if keypad_cancel or text_cancel:
        changed, promoted = cancel_visit(conn, visit_id)
        if changed:
            reason = "The customer explicitly cancelled the visit and opted out of future calls." if opted_out else "The customer explicitly cancelled the visit."
            return result("cancelled", reason, promoted_visit_id=promoted, opted_out=opted_out)
        return result("already_cancelled", "The visit was already cancelled.")
    if opted_out:
        return result("opted_out", "The customer asked to stop calls. The existing reservation was preserved.", opted_out=True)
    if unanswered:
        return review("The call ended before the customer’s follow-up could be resolved.")

    if state.get("availability_unresolved"):
        return review("The customer said they would be unavailable. Please clarify whether to cancel or move the visit.", "clarification_required")
    # A model intent alone cannot authorize a booking change.
    action = state.get("menu_intent")
    for item in details:
        message = normalize("NFC", item["raw_message"]).casefold().strip()
        if item["intent"] == "reschedule" and item["move_requested"] and not CONDITIONAL.search(message):
            action = "reschedule"
        elif item["intent"] == "confirm" and CONFIRM.search(message) and "?" not in message:
            action = "confirm"
    if not latest or latest["intent"] not in {"confirm", "reschedule", "details"} or action not in {"confirm", "reschedule"}:
        return review("The customer has not given a clear booking instruction with details.", "clarification_required")
    preference = next((item for item in reversed(details) if item["preferred_time_text"]), None)
    if preference and preference["time_precision"] == "ambiguous":
        return review("Please give one exact hour on the visit day before the booking can be changed.", "clarification_required")
    if not preference or (action == "confirm" and not all(any(item[field] for item in details) for field in ("appliance_problem", "landmark"))):
        return review("The appliance problem, landmark, or preferred time is still missing.", "clarification_required")
    time_text = preference["preferred_time_text"]
    same_slot = bool(EXISTING.fullmatch(time_text.strip(" .।").casefold()))
    hour = slot_hour(time_text) if preference["time_precision"] == "explicit" else None
    source = preference["raw_message"].casefold().strip(" .।")
    corrected = re.sub(r"^actually[, ]+|\s+instead$", "", source)
    requested = corrected == time_text.casefold().strip(" .।") or TIME_REQUEST.search(source) or same_slot
    if not requested or OTHER_TIME.search(source) or QUALIFIER.search(source) or (hour is None and not same_slot):
        return review("Please give one exact hour on the visit day before the booking can be changed.", "clarification_required")
    keep_slot = same_slot or hour == visit["start_hour"]
    if not keep_slot and action != "reschedule":
        return review("The preferred time differs from the existing booking. Please confirm that you want to reschedule.",
                      "clarification_required")
    if has_pending_urgent_review(conn, visit_id):
        reason = "An urgent review must be resolved before this visit can be confirmed or moved."
        if visit["status"] != "review":
            return review(reason)
        handoff.update(required=True, reason=reason, priority="normal")
        return result("human_review", reason)
    if keep_slot:
        confirm_visit(conn, visit_id)
        return result("confirmed", "The customer accepted the existing appointment window.", slot_id=visit["slot_id"])

    target = next((slot for slot in available_slots(conn, visit["service_date"]) if slot["start_hour"] == hour), None)
    if target:
        changed, promoted = reschedule_visit(conn, visit_id, target["id"])
        if changed:
            return result("rescheduled", "The customer requested a valid replacement window and it was reserved.",
                          slot_id=target["id"], promoted_visit_id=promoted)
    return review("The requested window is unavailable. The original slot remains reserved.", "slot_unavailable")
