"""Procedural-memory extractor: turn repeated approved sourcing decisions into proposed rules.

Proposals go through the shared rule lifecycle (``ProcedureStore.propose``), which raises an
approval request; nothing becomes active without a human.
"""

from collections import defaultdict
from datetime import timedelta
from typing import Any

import structlog

from supply_chain_agent.agents.reorder.graph import AGENT_ID
from supply_chain_agent.core.db import C
from supply_chain_agent.core.runtime import Runtime
from supply_chain_agent.core.time import utcnow
from supply_chain_agent.domain.model import FDA_REQUIRED_CATEGORIES

log = structlog.get_logger()

EVIDENCE_STATUSES = ("approved", "in_transit", "received")


def extract_procedures(runtime: Runtime, window_days: int = 30, min_evidence: int = 5) -> list[dict[str, Any]]:
    db, realm = runtime.db, runtime.realm_id
    since = utcnow() - timedelta(days=window_days)
    rows = db[C.PURCHASE_ORDERS].aggregate([
        {"$match": {"realm_id": realm, "status": {"$in": list(EVIDENCE_STATUSES)}, "created_at": {"$gte": since}}},
        {"$group": {"_id": {"product_id": "$product_id", "dc_id": "$dc_id", "supplier_id": "$supplier_id"},
                    "count": {"$sum": 1}, "quantity": {"$sum": "$quantity"}, "spend": {"$sum": "$total_cost"},
                    "po_ids": {"$push": "$po_id"}}},
    ])
    categories = {p["product_id"]: p.get("category", "general")
                  for p in db[C.PRODUCTS].find({"realm_id": realm}, {"_id": 0, "product_id": 1, "category": 1})}
    groups: dict[tuple[str, str, str], dict[str, Any]] = defaultdict(
        lambda: {"count": 0, "quantity": 0, "spend": 0.0, "po_ids": [], "product_ids": set()})
    for row in rows:
        key = row["_id"]
        category = categories.get(key["product_id"], "general")
        g = groups[(category, key["dc_id"], key["supplier_id"])]
        g["count"] += row["count"]
        g["quantity"] += row["quantity"] or 0
        g["spend"] += row["spend"] or 0
        g["po_ids"] += row["po_ids"]
        g["product_ids"].add(key["product_id"])

    proposals = []
    for (category, dc, supplier_id), g in sorted(groups.items()):
        if g["count"] < min_evidence:
            continue
        supplier = db[C.SUPPLIERS].find_one({"realm_id": realm, "supplier_id": supplier_id}, {"_id": 0}) or {}
        if category in FDA_REQUIRED_CATEGORIES and not supplier.get("fda_registered"):
            continue  # never propose a rule the FDA guardrail would reject
        name = supplier.get("name", supplier_id)
        rule = runtime.procedures.propose(
            AGENT_ID,
            f"Prefer {name} ({supplier_id}) for {category} products at {dc}",
            pattern=f"Replenishing {category} products at {dc}",
            category="supplier",
            source="extractor",
            evidence={"po_count": g["count"], "po_ids": sorted(g["po_ids"])[:20],
                      "product_ids": sorted(g["product_ids"]), "total_quantity": g["quantity"],
                      "total_spend": round(g["spend"], 2), "window_days": window_days},
        )
        log.info("reorder_rule_proposed", rule_id=rule.get("rule_id"), supplier=supplier_id, dc=dc,
                 evidence=g["count"])
        proposals.append(rule)
    return proposals
