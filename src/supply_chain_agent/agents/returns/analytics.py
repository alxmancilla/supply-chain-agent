"""Returns analytics: supplier scorecards, root-cause aggregation and grounded Q&A."""

import json
from collections import Counter, defaultdict
from datetime import timedelta
from typing import Any

from pymongo.database import Database

from supply_chain_agent.agents.returns.schemas import APPROVE_DECISIONS, QUALITY_CATEGORIES, RootCauseRequest
from supply_chain_agent.core.bootstrap import KNOWLEDGE_TEXT_INDEX, KNOWLEDGE_VECTOR_INDEX, RETURNS_VECTOR_INDEX
from supply_chain_agent.core.db import C
from supply_chain_agent.core.prompts import load_prompt, render, system_prompt, untrusted
from supply_chain_agent.core.retrieval import SearchSpec
from supply_chain_agent.core.runtime import Runtime
from supply_chain_agent.core.settings import Settings
from supply_chain_agent.core.time import utcnow

RETURNS_SPEC = SearchSpec(
    RETURNS_VECTOR_INDEX, "case_text",
    project=("return_id", "category", "decision", "disposition", "outcome", "product_id", "lot_id",
             "facility_id", "supplier_id"),
)
KNOWLEDGE_SPEC = SearchSpec(KNOWLEDGE_VECTOR_INDEX, "text", KNOWLEDGE_TEXT_INDEX, ("doc_id", "doc_type", "title"))

SCORECARD_WINDOW_DAYS = 90
DEFECT_INCREMENT_PCT = 0.25


def _dump(obj: Any) -> str:
    return json.dumps(obj, default=str, separators=(",", ":"))


def confirmed_quality_return(doc: dict[str, Any]) -> bool:
    """A defective-device or excursion return the business accepted and nobody later marked wrong."""
    if doc.get("category") not in QUALITY_CATEGORIES or doc.get("outcome") == "incorrect":
        return False
    return doc.get("outcome") == "correct" or doc.get("decision") in APPROVE_DECISIONS


def update_supplier_scorecard(db: Database, settings: Settings, supplier_id: str | None) -> dict[str, Any] | None:
    """Recompute a supplier's quality fields from return outcomes.

    Formula (deliberately simple and explainable):

    * ``baseline_defect_rate_pct`` is the scorecard's defect rate the first time returns touch it.
    * ``defect_rate_pct = baseline + 0.25 × confirmed quality returns in the trailing 90 days``, where a
      confirmed quality return is a ``defective_device`` / ``temperature_excursion`` return that was
      approved or marked correct, and not later marked incorrect.
    * ``quality_score = clamp(5 − defect_rate_pct / 2, 1, 5)``, rounded to one decimal.

    The reorder agent reads these fields when ranking suppliers, which closes the feedback loop.
    """
    if not supplier_id:
        return None
    realm = settings.realm_id
    supplier = db[C.SUPPLIERS].find_one({"realm_id": realm, "supplier_id": supplier_id}, {"_id": 0, "scorecard": 1})
    if supplier is None:
        return None
    card = supplier.get("scorecard") or {}
    baseline = float(card.get("baseline_defect_rate_pct", card.get("defect_rate_pct", 0.0)) or 0.0)
    since = utcnow() - timedelta(days=SCORECARD_WINDOW_DAYS)
    docs = list(db[C.RETURNS].find(
        {"realm_id": realm, "supplier_id": supplier_id, "created_at": {"$gte": since}},
        {"_id": 0, "category": 1, "outcome": 1, "decision": 1},
    ))
    confirmed = sum(1 for d in docs if confirmed_quality_return(d))
    defect_rate = round(baseline + DEFECT_INCREMENT_PCT * confirmed, 2)
    quality = round(min(5.0, max(1.0, 5.0 - defect_rate / 2)), 1)
    update = {
        "scorecard.baseline_defect_rate_pct": baseline,
        "scorecard.defect_rate_pct": defect_rate,
        "scorecard.quality_score": quality,
        "scorecard.confirmed_quality_returns_90d": confirmed,
        "scorecard.returns_90d": len(docs),
        "scorecard.updated_at": utcnow(),
    }
    db[C.SUPPLIERS].update_one({"realm_id": realm, "supplier_id": supplier_id}, {"$set": update})
    return {"supplier_id": supplier_id, "defect_rate_pct": defect_rate, "quality_score": quality,
            "confirmed_quality_returns_90d": confirmed, "returns_90d": len(docs)}


def _weekly_trend(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[str, Counter] = defaultdict(Counter)
    for d in docs:
        created = d.get("created_at")
        if created is None:
            continue
        year, week, _ = created.isocalendar()
        buckets[f"{year}-W{week:02d}"][d.get("category") or "other"] += 1
    return [{"week": week, "total": sum(c.values()), "by_category": dict(c)} for week, c in sorted(buckets.items())]


def return_analytics(db: Database, settings: Settings, req: RootCauseRequest) -> dict[str, Any]:
    realm = settings.realm_id
    match: dict[str, Any] = {"realm_id": realm, "created_at": {"$gte": utcnow() - timedelta(days=req.days)}}
    if req.product_id:
        match["product_id"] = req.product_id
    if req.supplier_id:
        match["supplier_id"] = req.supplier_id
    coll = db[C.RETURNS]

    by_category = [
        {"category": r["_id"], "count": r["count"], "order_value": round(r["order_value"], 2)}
        for r in coll.aggregate([
            {"$match": match},
            {"$group": {"_id": "$category", "count": {"$sum": 1}, "order_value": {"$sum": "$order_value"}}},
            {"$sort": {"count": -1, "_id": 1}},
        ])
    ]
    top = list(coll.aggregate([
        {"$match": match},
        {"$group": {"_id": {"product_id": "$product_id", "lot_id": "$lot_id", "supplier_id": "$supplier_id"},
                    "count": {"$sum": 1}, "product_name": {"$first": "$product_name"},
                    "categories": {"$addToSet": "$category"}, "return_ids": {"$push": "$return_id"}}},
        {"$sort": {"count": -1}},
        {"$limit": 5},
        {"$project": {"_id": 0, "product_id": "$_id.product_id", "lot_id": "$_id.lot_id",
                      "supplier_id": "$_id.supplier_id", "count": 1, "product_name": 1, "categories": 1,
                      "return_ids": 1}},
        {"$lookup": {"from": C.SUPPLIERS, "localField": "supplier_id", "foreignField": "supplier_id",
                     "as": "suppliers"}},
    ]))
    for row in top:
        # $lookup cannot be realm-filtered with localField/foreignField; scope in Python.
        supplier = next((s for s in row.pop("suppliers", []) if s.get("realm_id") == realm), None) or {}
        row["supplier_name"] = supplier.get("name")
        row["scorecard"] = {k: v for k, v in (supplier.get("scorecard") or {}).items() if k != "updated_at"}
        row["categories"] = sorted(row.get("categories") or [])
        row["return_ids"] = sorted(row.get("return_ids") or [])
    docs = list(coll.find(match, {"_id": 0, "created_at": 1, "category": 1}))
    return {
        "window_days": req.days,
        "filters": {"product_id": req.product_id, "supplier_id": req.supplier_id},
        "total_returns": len(docs),
        "by_category": by_category,
        "top_products": top,
        "weekly_trend": _weekly_trend(docs),
    }


def root_cause(runtime: Runtime, req: RootCauseRequest) -> dict[str, Any]:
    db, settings = runtime.db, runtime.settings
    realm = settings.realm_id
    analytics = return_analytics(db, settings, req)
    degraded: list[str] = []
    if not analytics["total_returns"]:
        return {"analytics": analytics, "narrative": "No returns match these filters in the selected window.",
                "sources": [], "degraded": degraded}

    lead = analytics["top_products"][0] if analytics["top_products"] else {}
    top_category = analytics["by_category"][0]["category"] if analytics["by_category"] else ""
    query = " ".join(str(p) for p in (lead.get("product_name"), lead.get("lot_id"), top_category,
                                      lead.get("supplier_name")) if p)
    similar: list[dict[str, Any]] = []
    knowledge: list[dict[str, Any]] = []
    try:
        filter_: dict[str, Any] = {"realm_id": realm}
        if lead.get("product_id"):
            filter_["product_id"] = lead["product_id"]
        similar = runtime.search(db[C.RETURNS], RETURNS_SPEC, query, settings, filter_, 5).hits
    except Exception as exc:
        degraded.append(f"root_cause:similar:{exc.__class__.__name__}")
    try:
        knowledge = runtime.search(db[C.KNOWLEDGE], KNOWLEDGE_SPEC, f"{query} corrective action policy", settings,
                                   {"realm_id": realm}, 4).hits
    except Exception as exc:
        degraded.append(f"root_cause:knowledge:{exc.__class__.__name__}")

    sources = sorted({h["return_id"] for h in similar if h.get("return_id")}
                     | {r for row in analytics["top_products"] for r in row["return_ids"]}
                     | {h["doc_id"] for h in knowledge if h.get("doc_id")})
    context = "\n\n".join([
        f"## analytics\n{_dump(analytics)}",
        "## similar_cases\n" + "\n".join(f"[{h.get('return_id')}] {h.get('case_text', '')}" for h in similar),
        "## knowledge\n" + "\n".join(f"[{h.get('doc_id')}] {h.get('text', '')}" for h in knowledge),
    ])
    prompt = render(load_prompt("returns", "root_cause"), context=untrusted("context", context))
    try:
        narrative = runtime.get_llm().text(system_prompt("returns"), prompt).value
    except Exception as exc:
        degraded.append(f"root_cause:llm:{exc.__class__.__name__}")
        narrative = (f"{analytics['total_returns']} returns in {req.days} days; most common category "
                     f"{top_category or 'n/a'}; top product {lead.get('product_id', 'n/a')} lot "
                     f"{lead.get('lot_id', 'n/a')} ({lead.get('count', 0)} returns).")
    return {"analytics": analytics, "narrative": narrative, "sources": sources, "degraded": degraded}


NO_DATA_ANSWER = "I could not find any returns records or policies relevant to that question."


def answer_question(runtime: Runtime, question: str) -> dict[str, Any]:
    db, settings = runtime.db, runtime.settings
    realm = settings.realm_id
    degraded: list[str] = []
    cases: list[dict[str, Any]] = []
    knowledge: list[dict[str, Any]] = []
    try:
        cases = runtime.search(db[C.RETURNS], RETURNS_SPEC, question, settings, {"realm_id": realm}, 5).hits
    except Exception as exc:
        degraded.append(f"qa:returns:{exc.__class__.__name__}")
    try:
        knowledge = runtime.search(db[C.KNOWLEDGE], KNOWLEDGE_SPEC, question, settings, {"realm_id": realm}, 4).hits
    except Exception as exc:
        degraded.append(f"qa:knowledge:{exc.__class__.__name__}")
    if not cases and not knowledge:
        return {"answer": NO_DATA_ANSWER, "sources": [], "degraded": degraded}

    context = "\n\n".join([
        "## returns\n" + "\n".join(
            f"[{h.get('return_id')}] {h.get('case_text', '')} | decision={h.get('decision')} "
            f"disposition={h.get('disposition')} outcome={h.get('outcome')}" for h in cases),
        "## knowledge\n" + "\n".join(f"[{h.get('doc_id')}] {h.get('text', '')}" for h in knowledge),
    ])
    prompt = render(load_prompt("returns", "qa"), context=untrusted("context", context),
                    question=untrusted("user_message", question))
    try:
        result = runtime.get_llm().text(system_prompt("returns"), prompt)
    except Exception as exc:
        return {"answer": "The assistant is temporarily unavailable; relevant records: "
                          + ", ".join(sorted({h.get("return_id") or h.get("doc_id") for h in cases + knowledge})),
                "sources": [], "degraded": [*degraded, f"qa:llm:{exc.__class__.__name__}"]}
    known = {h.get("return_id") for h in cases} | {h.get("doc_id") for h in knowledge}
    cited = sorted(i for i in known if i and i in result.value)
    if not cited:
        degraded.append("citations_missing")
    return {"answer": result.value, "sources": cited, "degraded": degraded, "usage": result.usage}
