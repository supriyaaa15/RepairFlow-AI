"""Deterministic keypad and text input for the simulated call."""

import re
from typing import Literal, TypedDict
from unicodedata import decimal

Language = Literal["en", "hi"]
MenuIntent = Literal["confirm", "cancel", "reschedule"]
Keypad = {"1": "confirm", "2": "cancel", "3": "reschedule"}

MENU = {
    "en": "Press 1 to confirm tomorrow’s visit, 2 to cancel, 3 to reschedule.",
    "hi": "कल की विज़िट पक्की करने के लिए 1, रद्द करने के लिए 2, या समय बदलने के लिए 3 दबाएँ।",
}
DETAIL_PROMPT = {
    "en": "Please tell me the appliance problem, a nearby landmark, and the time you prefer.",
    "hi": "कृपया उपकरण की समस्या, पास की कोई पहचान वाली जगह और अपना पसंदीदा समय बताइए।",
}
RESCHEDULE_PROMPT = {
    "en": "I can move the visit within its original service day. What is wrong with the appliance, "
          "what is a nearby landmark, and what exact time are you available that day?",
    "hi": "मैं विज़िट का समय उसी तय दिन में बदल सकता हूँ। उपकरण में क्या समस्या है, "
          "पास में कौन-सी पहचान वाली जगह है, और उस दिन आप किस निश्चित समय पर उपलब्ध हैं?",
}
REPLIES = {
    "cancel": ("I have noted your request to cancel tomorrow’s visit.", "मैंने कल की विज़िट रद्द करने का आपका अनुरोध दर्ज किया है।"),
    "invalid_key": ("That key is not a menu option.", "यह अंक मेनू का विकल्प नहीं है।"),
    "no_answer": ("No answer. The visit still needs confirmation.", "कोई जवाब नहीं मिला। विज़िट की पुष्टि अभी बाकी है।"),
}


class CallInput(TypedDict):
    raw: str | None
    kind: Literal["key", "invalid_key", "no_answer", "text"]
    outcome: str
    reply: str | None


def interpret_response(raw: str | None, *, language: Language = "en", expecting_key: bool = True) -> CallInput:
    value = raw.strip() if raw is not None else ""
    locale = 0 if language == "en" else 1
    if not value:
        return {"raw": raw, "kind": "no_answer", "outcome": "no_answer", "reply": REPLIES["no_answer"][locale]}
    if expecting_key and re.fullmatch(r"[\d*#]+", value):
        key = str(decimal(value, -1)) if len(value) == 1 else value
        intent = Keypad.get(key)
        if intent is None:
            return {"raw": raw, "kind": "invalid_key", "outcome": "invalid_key",
                    "reply": f"{REPLIES['invalid_key'][locale]} {MENU[language]}"}
        reply = REPLIES["cancel"][locale] if intent == "cancel" else DETAIL_PROMPT[language]
        if intent == "reschedule":
            reply = RESCHEDULE_PROMPT[language]
        return {"raw": raw, "kind": "key", "outcome": intent, "reply": reply}
    return {"raw": raw, "kind": "text", "outcome": "free_text", "reply": None}
