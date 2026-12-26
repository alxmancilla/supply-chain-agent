"""Outcome feedback: reward applied rules, evaluate mistakes and stage (never activate) new rules."""

import json
from typing import Any

from supply_chain_agent.agents.returns import analytics
from supply_chain_agent.agents.returns.schemas import Evaluation, FeedbackRequest
from supply_chain_agent.core.db import C
from supply_chain_agent.core.prompts import load_prompt, render, system_prompt, untrusted
from supply_chain_agent.core.runtime import Runtime
from supply_chain_agent.core.time import event, utcnow
from supply_chain_agent.domain.model import AGENT_RETURNS

REWARD = 0.5

_CASE_FIELDS = ("return_id", "facility_id", "product_id", "product_name", "lot_id", "supplier_id", "category",
                "case_text", "decision", "triage_reasoning", "triage_confidence", "flags", "disposition",
                "disposition_reason", "applied_rule_ids", "status")


def record_feedback(runtime: Runtime, return_id: str, req: FeedbackRequest) -> dict[str, Any]:
    """Record a human verdict on a processed return.

    Raises ``LookupError`` when the return does not exist in this realm.
    """
    db, settings = runtime.db, runtime.settings
    query = {"realm_id": settings.realm_id, "return_id": return_id}
    doc = db[C.RETURNS].find_one(query, {"_id": 0})
    if doc is None:
        raise LookupError(f"return {return_id!r} not found")
    previous = doc.get("outcome")
    # Only the request that actually changes the outcome rewards rules; a concurrent duplicate matches nothing.
    changed = db[C.RETURNS].update_one({**query, "outcome": {"$ne": req.outcome}}, {
        "$set": {"outcome": req.outcome, "outcome_notes": req.notes, "feedback_at": utcnow(), "updated_at": utcnow()},
        "$push": {"events": event("feedback", "human", f"{req.outcome}: {req.notes}".strip(": "))},
    }).modified_count == 1
    if not changed:
        db[C.RETURNS].update_one(query, {"$set": {"outcome_notes": req.notes, "updated_at": utcnow()}})

    rule_ids = list(doc.get("applied_rule_ids") or [])
    delta = REWARD if req.outcome == "correct" else -REWARD
    rewarded = runtime.procedures.reward(rule_ids, delta) if changed else 0
    summary: dict[str, Any] = {
        "return_id": return_id, "outcome": req.outcome, "previous_outcome": previous,
        "rewarded_rule_ids": rule_ids if rewarded else [], "reward_delta": delta if rewarded else 0.0,
        "evaluation": None, "proposed_rule": None, "scorecard": None, "degraded": [],
    }

    if req.outcome == "incorrect":
        case = {k: doc.get(k) for k in _CASE_FIELDS}
        rules = [runtime.procedures.get(r) for r in rule_ids]
        prompt = render(
            load_prompt("returns", "evaluate"),
            case=untrusted("context", json.dumps(case, default=str, indent=1)),
            rules=untrusted("context", "\n".join(f"[{r['rule_id']}] {r['rule']}" for r in rules if r) or "(none)"),
            notes=untrusted("reviewer_notes", req.notes or "(no notes provided)"),
        )
        try:
            result = runtime.get_llm().structured(system_prompt("returns"), prompt, Evaluation)
            evaluation: Evaluation = result.value
            summary["evaluation"] = evaluation.model_dump()
            summary["usage"] = result.usage
        except Exception as exc:
            evaluation = None  # type: ignore[assignment]
            summary["degraded"].append(f"evaluate:{exc.__class__.__name__}")
        if evaluation is not None and evaluation.new_rule.strip():
            rule = runtime.procedures.propose(
                AGENT_RETURNS, evaluation.new_rule, pattern=evaluation.new_pattern, category="triage",
                source="evaluation", evidence={"return_id": return_id, "severity": evaluation.severity,
                                               "notes": req.notes[:500]},
            )
            summary["proposed_rule"] = {k: rule.get(k) for k in ("rule_id", "rule", "pattern", "status",
                                                                 "approval_id", "deduplicated")}
        db[C.RETURNS].update_one(query, {"$set": {"evaluation": summary["evaluation"],
                                                  "proposed_rule_id": (summary["proposed_rule"] or {}).get("rule_id")}})

    try:
        summary["scorecard"] = analytics.update_supplier_scorecard(db, settings, doc.get("supplier_id"))
    except Exception as exc:
        summary["degraded"].append(f"scorecard:{exc.__class__.__name__}")
    return summary
