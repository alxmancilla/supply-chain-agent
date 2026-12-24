import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

ReturnCategory = Literal[
    "damaged_in_transit",
    "temperature_excursion",
    "expired_short_dated",
    "recalled_lot",
    "wrong_item",
    "overstock",
    "defective_device",
    "other",
]
TriageDecision = Literal["approve_credit", "approve_replacement", "reject", "escalate_to_human"]
Disposition = Literal[
    "return_to_stock",
    "quarantine",
    "return_to_manufacturer",
    "reverse_distributor_destroy",
    "credit_no_return",
]
ReturnStatus = Literal["escalated", "approved", "rejected", "disposed"]

APPROVE_DECISIONS: frozenset[str] = frozenset({"approve_credit", "approve_replacement"})
QUALITY_CATEGORIES: frozenset[str] = frozenset({"defective_device", "temperature_excursion"})

_WS = re.compile(r"\s+")
_ID = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"


def clean_text(value: object) -> object:
    """Strip NUL bytes and collapse whitespace so stored and embedded text is stable."""
    if not isinstance(value, str):
        return value
    return _WS.sub(" ", value.replace("\x00", "")).strip()


class ReturnRequest(BaseModel):
    """A facility's request to return product to the distributor."""

    facility_id: str = Field(pattern=_ID)
    order_id: str = Field(pattern=_ID)
    product_id: str = Field(pattern=_ID)
    lot_id: str = Field(pattern=_ID)
    reason: str = Field(min_length=1, max_length=1000)
    order_value: float = Field(ge=0)
    quantity: int = Field(default=1, ge=1)
    recall_notice: bool = False
    supplier_id: str | None = Field(default=None, pattern=_ID)

    _clean = field_validator("reason", mode="before")(clean_text)


class Classification(BaseModel):
    category: ReturnCategory
    reason_normalized: str = Field(min_length=1, max_length=400)
    confidence: float = Field(ge=0, le=1)


class Triage(BaseModel):
    decision: TriageDecision
    reasoning: str = ""
    confidence: float = Field(default=0.5, ge=0, le=1)
    flags: list[str] = Field(default_factory=list)
    applied_rule_ids: list[str] = Field(default_factory=list)


class DispositionChoice(BaseModel):
    disposition: Disposition
    reason: str = ""


class FeedbackRequest(BaseModel):
    outcome: Literal["correct", "incorrect"]
    notes: str = Field(default="", max_length=2000)

    _clean = field_validator("notes", mode="before")(clean_text)


class Evaluation(BaseModel):
    was_correct: bool
    explanation: str = ""
    new_pattern: str = ""
    new_rule: str = ""
    severity: Literal["low", "medium", "high"] = "low"


class QARequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)

    _clean = field_validator("question", mode="before")(clean_text)


class QAAnswer(BaseModel):
    answer: str
    sources: list[str] = Field(default_factory=list)
    degraded: list[str] = Field(default_factory=list)


class RootCauseRequest(BaseModel):
    product_id: str | None = Field(default=None, pattern=_ID)
    supplier_id: str | None = Field(default=None, pattern=_ID)
    days: int = Field(default=90, ge=1, le=365)
