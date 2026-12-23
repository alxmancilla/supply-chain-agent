from datetime import datetime
from typing import Literal

from pydantic import AliasChoices, BaseModel, Field

Confidence = Literal["high", "medium", "low"]


class Recommendation(BaseModel):
    """What the model drafts. Totals and prices are recomputed deterministically by the validator."""

    supplier_id: str
    quantity: int = Field(ge=0)
    unit_price: float = Field(ge=0)
    expedite: bool = False
    confidence: Confidence = "medium"
    rationale: str = ""
    applied_rule_ids: list[str] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)


class AlertInput(BaseModel):
    """Validated shape of the inventory snapshot an alert is built from."""

    realm_id: str = Field(min_length=1)
    product_id: str = Field(min_length=1)
    dc_id: str = Field(min_length=1)
    on_hand: int = Field(ge=0)
    on_order: int = Field(ge=0)
    reorder_point: int = Field(ge=0)
    safety_stock: int = Field(default=0, ge=0)
    daily_use: float = Field(ge=0)


class InventoryEvent(BaseModel):
    """A WMS consumption event (Kafka). ``sku``/``location`` are accepted for the legacy producer."""

    product_id: str = Field(min_length=1, validation_alias=AliasChoices("product_id", "sku"))
    dc_id: str = Field(min_length=1, validation_alias=AliasChoices("dc_id", "location"))
    quantity: int = Field(gt=0, le=1_000_000)
    reason: str = "dispensing"
    timestamp: datetime | None = None
