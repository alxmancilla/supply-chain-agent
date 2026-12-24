"""Reorder alert creation shared by the simulator, the Kafka bridge and the API."""

from typing import Any
from uuid import uuid4

import structlog
from pydantic import ValidationError
from pymongo.database import Database

from supply_chain_agent.agents.reorder.schemas import AlertInput
from supply_chain_agent.agents.reorder.tools import days_of_stock
from supply_chain_agent.core.db import C
from supply_chain_agent.core.settings import Settings
from supply_chain_agent.core.time import event, utcnow

log = structlog.get_logger()

# An alert in one of these states already owns the (product, DC) pair; no duplicate is raised.
ACTIVE_STATUSES = ("pending", "processing", "awaiting_approval", "human_review")


def new_alert_id(product_id: str, dc_id: str) -> str:
    return f"ALERT-{product_id}-{dc_id}-{utcnow():%Y%m%d%H%M%S}-{uuid4().hex[:4]}"


def build_alert(inv: dict[str, Any], source: str) -> dict[str, Any]:
    """Canonical pending alert from an inventory snapshot. Raises ``ValidationError`` on bad input."""
    data = AlertInput.model_validate(inv)
    now = utcnow()
    return {
        "realm_id": data.realm_id,
        "alert_id": new_alert_id(data.product_id, data.dc_id),
        "product_id": data.product_id,
        "dc_id": data.dc_id,
        "on_hand": data.on_hand,
        "on_order": data.on_order,
        "reorder_point": data.reorder_point,
        "safety_stock": data.safety_stock,
        "daily_use": data.daily_use,
        "days_of_stock": days_of_stock(data.on_hand, data.daily_use),
        "status": "pending",
        "source": source,
        "rejection_count": 0,
        "error_count": 0,
        "created_at": now,
        "updated_at": now,
        "events": [event("pending", source, f"on_hand+on_order {data.on_hand + data.on_order} "
                                            f"< reorder point {data.reorder_point}")],
    }


def dead_letter(db: Database, realm_id: str, type_: str, payload: Any, error: str, source: str) -> None:
    db[C.DEAD_LETTERS].insert_one({
        "realm_id": realm_id,
        "type": type_,
        "source": source,
        "payload": payload if isinstance(payload, dict) else {"raw": repr(payload)[:2000]},
        "error": error[:2000],
        "attempts": 0,
        "resolved": False,
        "created_at": utcnow(),
    })


def insert_alert(db: Database, settings: Settings, inv: dict[str, Any], source: str) -> dict[str, Any] | None:
    """Insert a pending alert unless one is already active for the pair. Malformed input is dead-lettered."""
    payload = {k: v for k, v in inv.items() if k != "_id"}
    payload.setdefault("realm_id", settings.realm_id)
    if payload["realm_id"] != settings.realm_id:
        dead_letter(db, settings.realm_id, "alert", payload, "realm mismatch", source)
        return None
    try:
        alert = build_alert(payload, source)
    except ValidationError as exc:
        log.warning("alert_invalid", source=source, errors=exc.error_count())
        dead_letter(db, settings.realm_id, "alert", payload, str(exc), source)
        return None
    active = db[C.REORDER_ALERTS].find_one({
        "realm_id": settings.realm_id, "product_id": alert["product_id"], "dc_id": alert["dc_id"],
        "status": {"$in": list(ACTIVE_STATUSES)},
    }, {"_id": 0, "alert_id": 1})
    if active:
        return None
    db[C.REORDER_ALERTS].insert_one(alert)
    alert.pop("_id", None)
    log.info("alert_created", alert_id=alert["alert_id"], source=source)
    return alert


def push_event(db: Database, realm_id: str, alert_id: str, status: str, actor: str, note: str = "",
               **extra: Any) -> None:
    """Append a lifecycle event without changing the alert status."""
    db[C.REORDER_ALERTS].update_one(
        {"realm_id": realm_id, "alert_id": alert_id},
        {"$push": {"events": event(status, actor, note, **extra)}, "$set": {"updated_at": utcnow()}},
    )
