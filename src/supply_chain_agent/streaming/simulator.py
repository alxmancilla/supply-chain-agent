"""WMS stream simulator: consumes stock, raises reorder alerts and receives due purchase orders.

Every stock change is an atomic ``$inc`` guarded in the filter (``on_hand ≥ qty``), never a
read-modify-write, so the simulator, the Kafka bridge and the agent can run concurrently.
Control state lives in ``agent_state`` (``simulator:<realm>`` → ``{paused, speed}``).
"""

import random
import threading
from datetime import datetime
from typing import Any

import structlog
from pymongo import ReturnDocument
from pymongo.errors import PyMongoError

from supply_chain_agent.agents.reorder.alerts import insert_alert, push_event
from supply_chain_agent.core.db import C, run_transaction
from supply_chain_agent.core.runtime import Runtime
from supply_chain_agent.core.time import utcnow

log = structlog.get_logger()

DELIVERABLE_STATUSES = ("approved", "in_transit")


def apply_inventory_event(runtime: Runtime, product_id: str, dc_id: str, quantity: int, reason: str, *,
                          source: str = "simulator", ts: datetime | None = None) -> dict[str, Any]:
    """Consume ``quantity`` units, record consumption and raise an alert below the reorder point.

    Raises ``LookupError`` for an unknown (product, DC). Insufficient stock is a stockout: nothing
    is consumed, but the alert check still runs.
    """
    db, realm = runtime.db, runtime.realm_id
    if quantity <= 0:
        raise ValueError("quantity must be positive")
    key = {"realm_id": realm, "product_id": product_id, "dc_id": dc_id}
    inv = db[C.INVENTORY].find_one_and_update(
        {**key, "on_hand": {"$gte": quantity}},
        {"$inc": {"on_hand": -quantity}, "$set": {"updated_at": utcnow()}},
        projection={"_id": 0}, return_document=ReturnDocument.BEFORE,
    )
    stockout = inv is None
    if inv is not None:
        inv["on_hand"] -= quantity  # post-update value of this atomic decrement
    if stockout:
        inv = db[C.INVENTORY].find_one(key, {"_id": 0})
        if inv is None:
            raise LookupError(f"no inventory for {product_id} at {dc_id}")
    else:
        db[C.CONSUMPTION].insert_one({
            "ts": ts or utcnow(),
            "meta": {"realm_id": realm, "product_id": product_id, "dc_id": dc_id},
            "quantity": quantity, "reason": reason, "source": source,
        })
    alert = None
    if inv["on_hand"] + inv.get("on_order", 0) < inv["reorder_point"]:
        alert = insert_alert(db, runtime.settings, inv, source)
    return {"product_id": product_id, "dc_id": dc_id, "quantity": 0 if stockout else quantity,
            "on_hand": inv["on_hand"], "stockout": stockout, "alert_id": (alert or {}).get("alert_id")}


def deliver_due_orders(runtime: Runtime, now: datetime | None = None) -> list[str]:
    """Receive approved/in-transit POs whose ``expected_at`` has passed (status flip + stock move, atomically)."""
    db, realm, settings = runtime.db, runtime.realm_id, runtime.settings
    now = now or utcnow()
    due = list(db[C.PURCHASE_ORDERS].find(
        {"realm_id": realm, "status": {"$in": list(DELIVERABLE_STATUSES)}, "expected_at": {"$lte": now}},
        {"_id": 0, "po_id": 1}))
    delivered = []
    for row in due:
        def txn(session: Any, po_id: str = row["po_id"]) -> dict[str, Any] | None:
            po = db[C.PURCHASE_ORDERS].find_one_and_update(
                {"realm_id": realm, "po_id": po_id, "status": {"$in": list(DELIVERABLE_STATUSES)}},
                {"$set": {"status": "received", "received_at": now}},
                projection={"_id": 0}, return_document=ReturnDocument.BEFORE, session=session,
            )
            if po is None:
                return None  # someone else received it
            key = {"realm_id": realm, "product_id": po["product_id"], "dc_id": po["dc_id"]}
            db[C.INVENTORY].update_one(key, {"$inc": {"on_hand": po["quantity"], "on_order": -po["quantity"]},
                                             "$set": {"updated_at": now}}, session=session)
            db[C.INVENTORY].update_one({**key, "on_order": {"$lt": 0}}, {"$set": {"on_order": 0}}, session=session)
            return po

        po = run_transaction(runtime.client, settings.mongodb_transactions, txn)
        if po is None:
            continue
        delivered.append(po["po_id"])
        if po.get("alert_id"):
            push_event(db, realm, po["alert_id"], "stock_recovered", "simulator",
                       f"{po['po_id']} received: +{po['quantity']} units", po_id=po["po_id"])
    return delivered


def tick(runtime: Runtime, *, rng_seed: int | None = None, samples: int = 3, speed: float = 1.0) -> dict[str, Any]:
    """One simulation step: consume stock at a few random (product, DC) rows, then deliver due POs."""
    rng = random.Random(rng_seed)
    rows = list(runtime.db[C.INVENTORY].find({"realm_id": runtime.realm_id},
                                             {"_id": 0, "product_id": 1, "dc_id": 1, "daily_use": 1}))
    rows.sort(key=lambda r: (r["product_id"], r["dc_id"]))  # deterministic order for a given seed
    stats: dict[str, Any] = {"consumed": [], "alerts": [], "stockouts": [], "delivered": []}
    for row in rng.sample(rows, min(samples, len(rows))):
        qty = max(1, round(float(row.get("daily_use") or 1) * rng.uniform(0.15, 0.4) * max(speed, 0.1)))
        result = apply_inventory_event(runtime, row["product_id"], row["dc_id"], qty, "simulated_dispensing")
        stats["consumed"].append({k: result[k] for k in ("product_id", "dc_id", "quantity", "on_hand")})
        if result["stockout"]:
            stats["stockouts"].append(f"{row['product_id']}@{row['dc_id']}")
        if result["alert_id"]:
            stats["alerts"].append(result["alert_id"])
    stats["delivered"] = deliver_due_orders(runtime)
    return stats


def _state_id(runtime: Runtime) -> str:
    return f"simulator:{runtime.realm_id}"


def simulator_state(runtime: Runtime) -> dict[str, Any]:
    doc = runtime.db[C.AGENT_STATE].find_one({"_id": _state_id(runtime)}) or {}
    return {"paused": bool(doc.get("paused", False)), "speed": float(doc.get("speed", 1.0) or 1.0),
            "last_tick_at": doc.get("last_tick_at"), "ticks": int(doc.get("ticks", 0))}


def set_simulator_state(runtime: Runtime, *, paused: bool | None = None, speed: float | None = None) -> dict:
    update: dict[str, Any] = {}
    if paused is not None:
        update["paused"] = paused
    if speed is not None:
        update["speed"] = max(0.1, min(float(speed), 20.0))
    if update:
        runtime.db[C.AGENT_STATE].update_one({"_id": _state_id(runtime)}, {"$set": update}, upsert=True)
    return simulator_state(runtime)


def run(runtime: Runtime, stop_event: threading.Event, interval_seconds: float = 10.0) -> None:
    """Tick until ``stop_event`` is set. ``speed`` shortens the interval; ``paused`` skips ticks."""
    log.info("simulator_started", interval=interval_seconds)
    while not stop_event.is_set():
        state = simulator_state(runtime)
        if not state["paused"]:
            try:
                stats = tick(runtime)
                runtime.db[C.AGENT_STATE].update_one(
                    {"_id": _state_id(runtime)}, {"$set": {"last_tick_at": utcnow()}, "$inc": {"ticks": 1}},
                    upsert=True)
                if stats["alerts"] or stats["delivered"]:
                    log.info("simulator_tick", alerts=stats["alerts"], delivered=stats["delivered"])
            except PyMongoError:
                log.exception("simulator_tick_failed")
        stop_event.wait(interval_seconds / state["speed"])
    log.info("simulator_stopped")
