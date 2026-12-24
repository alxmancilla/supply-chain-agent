from typing import Literal

from pydantic import BaseModel, Field

Intent = Literal["shipment", "carrier", "policy", "rule", "memory", "general"]
Branch = Literal["snapshot", "knowledge", "memories", "episodes", "procedures", "carriers"]
ActionType = Literal["none", "expedite", "carrier_switch", "reallocation", "standing_rule"]


class IntentDecision(BaseModel):
    intent: Intent
    reason: str = ""


class EvidenceReflection(BaseModel):
    sufficient: bool
    followup_query: str = ""


class ActionProposal(BaseModel):
    action: ActionType = "none"
    shipment_id: str | None = None
    product_id: str | None = None
    carrier_id: str | None = None
    from_dc: str | None = None
    to_dc: str | None = None
    quantity: int | None = Field(default=None, ge=0)
    estimated_cost_usd: float | None = Field(default=None, ge=0)
    rule: str | None = None
    pattern: str | None = None
    category: str | None = None
    rationale: str = ""
    source_ids: list[str] = Field(default_factory=list)
