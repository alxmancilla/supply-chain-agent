"""Deterministic lookups, guardrails and approval policy for the reorder agent (all realm-scoped).

Coverage model (POL-REORDER-03):

* ``position = on_hand + on_order`` — ``inventory.on_order`` already includes every open PO this
  agent created (``apply_order`` increments it in the same transaction), so open POs are listed for
  context but never added again.
* ``coverage_gap = max(0, reorder_point - position)`` — the minimum the order must cover.
* ``recommended_min = coverage_gap + safety_stock`` — a hint to rebuild the buffer, not a guardrail.
* ``expedite`` when days of stock fall below two.
"""

from datetime import datetime, timedelta
from typing import Any

from pymongo.database import Database

from supply_chain_agent.core.db import C
from supply_chain_agent.core.settings import Settings
from supply_chain_agent.core.time import utcnow
from supply_chain_agent.domain.model import FDA_REQUIRED_CATEGORIES

OPEN_PO_STATUSES = ("proposed", "approved", "in_transit")
EXPEDITE_DAYS = 2.0
PRICE_TOLERANCE = 0.05
MAX_GAP_MULTIPLE = 10
TREND_THRESHOLD_PCT = 10.0


def days_of_stock(on_hand: float, daily_use: float) -> float | None:
    return round(float(on_hand) / float(daily_use), 1) if daily_use and daily_use > 0 else None


def assess(inv: dict[str, Any]) -> dict[str, Any]:
    on_hand, on_order = int(inv.get("on_hand", 0)), int(inv.get("on_order", 0))
    rop, safety = int(inv.get("reorder_point", 0)), int(inv.get("safety_stock", 0))
    gap = max(0, rop - (on_hand + on_order))
    dos = days_of_stock(on_hand, float(inv.get("daily_use") or 0))
    return {
        "on_hand": on_hand,
        "on_order": on_order,
        "reorder_point": rop,
        "safety_stock": safety,
        "daily_use": inv.get("daily_use"),
        "position": on_hand + on_order,
        "coverage_gap": gap,
        "recommended_min": gap + safety if gap else 0,
        "days_of_stock": dos,
        "expedite": dos is not None and dos < EXPEDITE_DAYS,
    }


def load_inventory(db: Database, realm_id: str, product_id: str, dc_id: str) -> dict[str, Any] | None:
    return db[C.INVENTORY].find_one({"realm_id": realm_id, "product_id": product_id, "dc_id": dc_id}, {"_id": 0})


def open_purchase_orders(db: Database, realm_id: str, product_id: str, dc_id: str) -> list[dict[str, Any]]:
    query = {"realm_id": realm_id, "product_id": product_id, "dc_id": dc_id, "status": {"$in": list(OPEN_PO_STATUSES)}}
    projection = {"_id": 0, "po_id": 1, "supplier_id": 1, "quantity": 1, "status": 1, "expected_at": 1}
    return list(db[C.PURCHASE_ORDERS].find(query, projection).sort("expected_at", 1))


def supplier_offers(db: Database, realm_id: str, product_id: str, category: str) -> list[dict[str, Any]]:
    """One row per supplier offering the product, flagged ``eligible`` by the FDA sourcing rule."""
    fda_required = category in FDA_REQUIRED_CATEGORIES
    out = []
    for sup in db[C.SUPPLIERS].find({"realm_id": realm_id, "offers.product_id": product_id}, {"_id": 0}):
        offer = next((o for o in sup.get("offers", []) if o.get("product_id") == product_id), None)
        if offer is None:
            continue
        fda = bool(sup.get("fda_registered"))
        out.append({
            "supplier_id": sup["supplier_id"],
            "name": sup.get("name", sup["supplier_id"]),
            "fda_registered": fda,
            "eligible": fda or not fda_required,
            "unit_price": float(offer["unit_price"]),
            "lead_time_days": int(offer.get("lead_time_days", 0)),
            "moq": int(offer.get("moq", 0)),
            "scorecard": sup.get("scorecard", {}),
            "notes": sup.get("notes", ""),
        })
    return sorted(out, key=lambda o: (not o["eligible"], o["unit_price"]))


def consumption_trend(db: Database, realm_id: str, product_id: str, dc_id: str, *, window_days: int = 14,
                      now: datetime | None = None) -> dict[str, Any]:
    """Average daily use over the last ``window_days`` vs the window before it (time-series collection)."""
    now = now or utcnow()
    windows = {"recent": (now - timedelta(days=window_days), now),
               "prior": (now - timedelta(days=2 * window_days), now - timedelta(days=window_days))}
    totals: dict[str, float] = {}
    samples = 0
    for name, (start, end) in windows.items():
        rows = list(db[C.CONSUMPTION].aggregate([
            {"$match": {"meta.realm_id": realm_id, "meta.product_id": product_id, "meta.dc_id": dc_id,
                        "ts": {"$gte": start, "$lt": end}}},
            {"$group": {"_id": None, "total": {"$sum": "$quantity"}, "n": {"$sum": 1}}},
        ]))
        totals[name] = float(rows[0]["total"]) if rows else 0.0
        samples += int(rows[0]["n"]) if rows else 0
    recent, prior = totals["recent"] / window_days, totals["prior"] / window_days
    pct = round((recent - prior) / prior * 100, 1) if prior > 0 else None
    if pct is None:
        trend = "unknown" if recent == 0 else "rising"
    elif pct > TREND_THRESHOLD_PCT:
        trend = "rising"
    elif pct < -TREND_THRESHOLD_PCT:
        trend = "falling"
    else:
        trend = "stable"
    return {"trend": trend, "pct_change": pct, "recent_avg_daily": round(recent, 1),
            "prior_avg_daily": round(prior, 1), "window_days": window_days, "samples": samples}


def validate_recommendation(rec: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    """Deterministic guardrails. ``ctx`` = {"offers": [...], "category": str, "coverage_gap": int}."""
    offers = {o["supplier_id"]: o for o in ctx.get("offers", [])}
    supplier_id = rec.get("supplier_id")
    offer = offers.get(supplier_id or "")
    if offer is None:
        return [f"supplier {supplier_id!r} has no offer for this product; choose one of {sorted(offers)}"]
    errors = []
    category = ctx.get("category", "")
    if category in FDA_REQUIRED_CATEGORIES and not offer.get("fda_registered"):
        errors.append(f"{category} products require an FDA-registered supplier; {supplier_id} is not registered")
    qty = int(rec.get("quantity") or 0)
    gap = int(ctx.get("coverage_gap", 0))
    moq = int(offer.get("moq", 0))
    if qty < gap:
        errors.append(f"quantity {qty} is below the coverage gap of {gap} units")
    if qty < moq:
        errors.append(f"quantity {qty} is below {supplier_id}'s minimum order quantity of {moq}")
    ceiling = MAX_GAP_MULTIPLE * max(gap, moq, 1)
    if qty > ceiling:
        errors.append(f"quantity {qty} exceeds the sanity ceiling of {ceiling} units ({MAX_GAP_MULTIPLE}x gap/moq)")
    price = float(rec.get("unit_price") or 0)
    if abs(price - offer["unit_price"]) > PRICE_TOLERANCE * offer["unit_price"]:
        errors.append(f"unit_price {price} differs from {supplier_id}'s offer price {offer['unit_price']} "
                      f"by more than {PRICE_TOLERANCE:.0%}")
    return errors


def build_order(rec: dict[str, Any], ctx: dict[str, Any], expedite_required: bool) -> dict[str, Any]:
    """Normalize a valid recommendation: offer price, deterministic total, lead time."""
    offer = next(o for o in ctx["offers"] if o["supplier_id"] == rec["supplier_id"])
    qty = int(rec["quantity"])
    return {
        "supplier_id": offer["supplier_id"],
        "supplier_name": offer["name"],
        "quantity": qty,
        "unit_price": offer["unit_price"],
        "total_cost": round(qty * offer["unit_price"], 2),
        "lead_time_days": offer["lead_time_days"],
        "expedite": bool(rec.get("expedite")) or expedite_required,
        "confidence": rec.get("confidence", "medium"),
        "rationale": rec.get("rationale", ""),
        "applied_rule_ids": list(rec.get("applied_rule_ids") or []),
        "source_ids": list(rec.get("source_ids") or []),
    }


def compute_order_decision(total_cost: float, confidence: str, settings: Settings) -> dict[str, Any]:
    """Auto-approve only high-confidence orders at or under the policy threshold."""
    limit = settings.reorder_auto_approve_max_usd
    if total_cost > limit:
        reason = f"over budget threshold (${total_cost:,.2f} > ${limit:,.0f})"
    elif confidence != "high":
        reason = f"confidence {confidence}"
    else:
        return {"auto_approve": True, "review_reason": None, "policy": f"high confidence, ≤ ${limit:,.0f}"}
    return {"auto_approve": False, "review_reason": reason,
            "policy": f"auto-approve ≤ ${limit:,.0f} at high confidence"}
