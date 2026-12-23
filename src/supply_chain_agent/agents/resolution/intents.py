"""Deterministic intent routing and entity extraction (LLM routing is only the fallback)."""

import re
from typing import Any

from supply_chain_agent.agents.resolution.schemas import Branch, Intent

INTENT_PATTERNS: list[tuple[Intent, re.Pattern[str]]] = [
    ("rule", re.compile(r"\b(going forward|from now on|always|never|standing rule|as a rule)\b", re.I)),
    # Document questions win over shipment keywords unless a specific shipment is named.
    ("policy", re.compile(r"^(?!.*\bSH-\d+).*\b(sop|policy|contract|playbook)\b", re.I)),
    ("memory", re.compile(r"\b(remember|last time|previously|what did we do)\b", re.I)),
    ("shipment", re.compile(r"\bSH-\d+\b|\b(late|delay(ed)?|hold|expedite|shortage|allocation|stuck)\b", re.I)),
    ("carrier", re.compile(r"\b(carriers?|lanes?|route|transit|surcharge|freight|truck|reefer)\b", re.I)),
    ("policy", re.compile(r"\b(policy|sop|contract|procedure|playbook|allowed|required)\b", re.I)),
    ("memory", re.compile(r"\b(remember|prefer(ence)?|last time|previous(ly)?|history|past)\b", re.I)),
]

BRANCHES: dict[Intent, list[Branch]] = {
    "shipment": ["snapshot", "knowledge", "memories", "episodes", "procedures", "carriers"],
    "carrier": ["carriers", "knowledge", "procedures"],
    "policy": ["knowledge", "procedures"],
    "rule": ["procedures", "memories"],
    "memory": ["memories", "episodes"],
    "general": ["knowledge", "memories", "procedures"],
}

ACTIONABLE: frozenset[str] = frozenset({"shipment", "carrier", "rule"})

# "DC" is excluded on purpose so "DC-TX" (a distribution center) is never read as a lane.
US_STATES = frozenset(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND "
    "OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split()
)

_SHIPMENT = re.compile(r"\bSH-\d+\b", re.I)
_PRODUCT = re.compile(r"\b(?:NDC|COLD|MED|PPE|LAB)-\d+\b", re.I)
_LANE = re.compile(r"\b([A-Z]{2})\s*(?:-|→|->|to)\s*([A-Z]{2})\b")
_DC = re.compile(r"\bDC-[A-Z]{2}\b", re.I)
_WEIGHT = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(?:k\s*)?(?:lb|lbs|pounds)\b", re.I)
_COLD = re.compile(r"\b(cold[- ]chain|refrigerated|reefer|insulin|vaccines?)\b", re.I)


def heuristic_intent(text: str) -> Intent | None:
    for intent, pattern in INTENT_PATTERNS:
        if pattern.search(text):
            return intent
    if "lane_id" in extract_entities(text):
        return "carrier"
    return None


def extract_entities(text: str) -> dict[str, Any]:
    entities: dict[str, Any] = {}
    if m := _SHIPMENT.search(text):
        entities["shipment_id"] = m.group(0).upper()
    if m := _PRODUCT.search(text):
        entities["product_id"] = m.group(0).upper()
    if dcs := _DC.findall(text):
        entities["dc_ids"] = [d.upper() for d in dcs]
    for m in _LANE.finditer(text):
        if m.group(1) in US_STATES and m.group(2) in US_STATES:
            entities["lane_id"] = f"{m.group(1)}-{m.group(2)}"
            break
    if m := _WEIGHT.search(text):
        value = float(m.group(1).replace(",", ""))
        entities["weight_lb"] = value * 1000 if re.search(r"\d\s*k\s*(lb|lbs|pounds)", m.group(0), re.I) else value
    if _COLD.search(text):
        entities["cold_chain"] = True
    return entities
