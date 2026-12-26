"""Autonomous replenishment: one graph thread per reorder alert (``reorder-<alert_id>``).

START → assess_alert ─(gap ≤ 0)→ finalize → END
             └→ gather_context ─(no eligible offer)→ escalate → END
                     └→ draft_recommendation → validate ─(invalid, < 3 attempts)→ draft_recommendation
                                                  ├─(invalid, 3 attempts)→ escalate → END
                                                  └→ decide_policy (auto-approve | approval ⏸)
                                                        → apply_order → write_memories → END
"""

import hashlib
import json
from collections.abc import Callable
from datetime import timedelta
from typing import Annotated, Any, TypedDict

import structlog
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from supply_chain_agent.agents.base import thread_id_of
from supply_chain_agent.agents.reorder import tools
from supply_chain_agent.agents.reorder.schemas import Recommendation
from supply_chain_agent.agents.reorder.tools import build_order, compute_order_decision, validate_recommendation
from supply_chain_agent.core.approvals import ApprovalDecision, ApprovalRequest, approval_id_for
from supply_chain_agent.core.context import Section, build_manifest, fit_sections
from supply_chain_agent.core.db import C, run_transaction
from supply_chain_agent.core.graphing import RESET, add_usage, extend_list, merge_dict, node, turn_reset
from supply_chain_agent.core.llm import StructuredOutputError
from supply_chain_agent.core.procedures import format_rules
from supply_chain_agent.core.prompts import load_prompt, render, system_prompt, untrusted
from supply_chain_agent.core.runtime import Runtime
from supply_chain_agent.core.time import event, utcnow
from supply_chain_agent.domain.model import AGENT_REORDER

AGENT_ID = AGENT_REORDER
__all__ = ["AGENT_ID", "apply_purchase_order", "build_graph", "compute_order_decision", "run_input", "thread_for",
           "validate_recommendation"]
MAX_DRAFT_ATTEMPTS = 3
GUARDRAILS = [
    "supplier must offer the product",
    "FDA-registered supplier for pharmaceutical/cold-chain/laboratory",
    "quantity ≥ coverage gap and ≥ supplier MOQ",
    f"quantity ≤ {tools.MAX_GAP_MULTIPLE}× max(gap, MOQ)",
    f"unit price within {tools.PRICE_TOLERANCE:.0%} of offer (normalized to offer)",
    "total cost computed deterministically",
    "auto-approve only under the USD threshold, from a known supplier at a stable price, with full context",
    "stock, supplier and price re-checked just before the order is written",
]

log = structlog.get_logger()


class ReorderState(TypedDict, total=False):
    alert_id: str
    alert: dict[str, Any]
    inventory: dict[str, Any]
    assessment: dict[str, Any]
    context: Annotated[dict[str, Any], merge_dict]
    recommendation: dict[str, Any] | None
    validation_errors: list[str]
    attempts: int
    order: dict[str, Any] | None
    decision: dict[str, Any] | None
    approval: dict[str, Any] | None
    po: dict[str, Any] | None
    outcome: dict[str, Any] | None
    escalation_reason: str
    manifest: dict[str, Any]
    trace: Annotated[list[str], extend_list]
    degraded: Annotated[list[str], extend_list]
    latency_ms: Annotated[dict[str, float], merge_dict]
    usage: Annotated[dict[str, int], add_usage]


def thread_for(alert_id: str) -> str:
    return f"reorder-{alert_id}"


def alert_of(thread_id: str) -> str:
    return thread_id.removeprefix("reorder-")


def run_input(alert_id: str) -> dict[str, Any]:
    """Fresh state for a run. A requeued alert (after a rejection) reuses its thread with a clean slate."""
    return {
        "alert_id": alert_id,
        "alert": {},
        "inventory": {},
        "assessment": {},
        "context": RESET,
        "recommendation": None,
        "validation_errors": [],
        "attempts": 0,
        "order": None,
        "decision": None,
        "approval": None,
        "po": None,
        "outcome": None,
        "escalation_reason": "",
        "manifest": {},
        "trace": RESET,
        **turn_reset(),
    }


def po_id_for(alert_id: str) -> str:
    return "PO-R-" + hashlib.sha1(alert_id.encode()).hexdigest()[:10].upper()


def apply_purchase_order(runtime: Runtime, alert: dict[str, Any], order: dict[str, Any],
                         approval: dict[str, Any], manifest: dict[str, Any],
                         recheck: Callable[[Any], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Create the PO, raise ``on_order`` and close the alert in one transaction.

    Idempotent: the PO is an upsert keyed by (realm_id, alert_id) and ``on_order`` is only
    incremented when that upsert inserted, so a resume or re-run never double counts.

    ``recheck(session)`` runs first inside the same transaction. If stock is now covered or a fact
    changed, nothing is written and the result carries ``recheck``. A concurrent stock change on the
    same inventory document makes the transaction retry, so the check runs again on fresh data.
    """
    db, settings, realm = runtime.db, runtime.settings, runtime.realm_id
    alert_id, now = alert["alert_id"], utcnow()
    po_id = po_id_for(alert_id)
    actor = approval.get("decided_by") or "policy"
    po_doc = {
        "realm_id": realm, "po_id": po_id, "alert_id": alert_id,
        "product_id": alert["product_id"], "dc_id": alert["dc_id"],
        "supplier_id": order["supplier_id"], "supplier_name": order.get("supplier_name"),
        "quantity": order["quantity"], "unit_price": order["unit_price"], "total_cost": order["total_cost"],
        "expedite": order.get("expedite", False), "status": "approved", "source": "reorder_agent",
        "approval_id": approval.get("approval_id"), "approved_by": actor,
        "applied_rule_ids": order.get("applied_rule_ids", []), "context_manifest": manifest,
        "created_at": now, "expected_at": now + timedelta(days=int(order.get("lead_time_days") or 0)),
    }

    def txn(session: Any) -> bool | dict[str, Any]:
        existing = db[C.PURCHASE_ORDERS].find_one({"realm_id": realm, "alert_id": alert_id}, {"_id": 1},
                                                  session=session)
        if existing is None and recheck is not None:
            checked = recheck(session)
            if checked["covered"] or checked["reasons"]:
                return checked
        result = db[C.PURCHASE_ORDERS].update_one(
            {"realm_id": realm, "alert_id": alert_id}, {"$setOnInsert": po_doc}, upsert=True, session=session)
        created = result.upserted_id is not None
        if created:
            db[C.INVENTORY].update_one(
                {"realm_id": realm, "product_id": alert["product_id"], "dc_id": alert["dc_id"]},
                {"$inc": {"on_order": order["quantity"]}, "$set": {"updated_at": now}}, session=session)
        db[C.REORDER_ALERTS].update_one(
            {"realm_id": realm, "alert_id": alert_id, "status": {"$ne": "processed"}},
            {"$set": {"status": "processed", "po_id": po_id, "processed_at": now, "updated_at": now},
             "$push": {"events": event("processed", actor, f"{po_id}: {order['quantity']} units from "
                                                          f"{order['supplier_id']} (${order['total_cost']:,.2f})")}},
            session=session)
        return created

    created = run_transaction(runtime.client, settings.mongodb_transactions, txn)
    if isinstance(created, dict):
        return {"po": None, "created": False, "recheck": created}
    po = db[C.PURCHASE_ORDERS].find_one({"realm_id": realm, "alert_id": alert_id}, {"_id": 0, "context_manifest": 0})
    return {"po": po, "created": created}


def _dump(obj: Any) -> str:
    return json.dumps(obj, default=str, separators=(",", ":"))


def build_graph(runtime: Runtime) -> Any:
    db, settings = runtime.db, runtime.settings
    realm = settings.realm_id

    def set_alert(alert_id: str, status: str, actor: str, note: str, **fields: Any) -> None:
        db[C.REORDER_ALERTS].update_one(
            {"realm_id": realm, "alert_id": alert_id},
            {"$set": {"status": status, "updated_at": utcnow(), **fields},
             "$push": {"events": event(status, actor, note)}},
        )

    @node("assess_alert")
    def assess_alert(state: ReorderState) -> dict[str, Any]:
        alert = db[C.REORDER_ALERTS].find_one({"realm_id": realm, "alert_id": state["alert_id"]}, {"_id": 0})
        if alert is None:
            raise LookupError(f"alert {state['alert_id']} not found")
        inv = tools.load_inventory(db, realm, alert["product_id"], alert["dc_id"])
        if inv is None:
            raise LookupError(f"no inventory for {alert['product_id']} at {alert['dc_id']}")
        return {"alert": alert, "inventory": inv, "assessment": tools.assess(inv), "trace": ["assess_alert"]}

    def after_assess(state: ReorderState) -> str:
        return "finalize" if state["assessment"]["coverage_gap"] <= 0 else "gather_context"

    @node("finalize")
    def finalize(state: ReorderState) -> dict[str, Any]:
        a = state["assessment"]
        note = f"covered: on_hand+on_order {a['position']} ≥ reorder point {a['reorder_point']}"
        db[C.REORDER_ALERTS].update_one(
            {"realm_id": realm, "alert_id": state["alert_id"], "status": {"$ne": "processed"}},
            {"$set": {"status": "processed", "resolution": "covered", "processed_at": utcnow(), "updated_at": utcnow()},
             "$push": {"events": event("processed", AGENT_ID, note)}},
        )
        return {"outcome": {"status": "covered", "note": note}, "trace": ["finalize"]}

    @node("gather_context")
    def gather_context(state: ReorderState) -> dict[str, Any]:
        alert = state["alert"]
        pid, dc = alert["product_id"], alert["dc_id"]
        product = db[C.PRODUCTS].find_one({"realm_id": realm, "product_id": pid}, {"_id": 0}) or {}
        category = product.get("category") or state["inventory"].get("category", "")
        ctx: dict[str, Any] = {"product": product, "category": category,
                               "offers": tools.supplier_offers(db, realm, pid, category)}
        degraded: list[str] = []

        def safe(name: str, fn: Any, default: Any) -> Any:
            try:
                return fn()
            except Exception as exc:  # retrieval is best-effort; the decision falls back to operational data
                log.warning("reorder_context_failed", source=name, error=exc.__class__.__name__)
                degraded.append(f"gather_context:{name}:{exc.__class__.__name__}")
                return default

        query = f"Reorder {pid} {product.get('name', '')} at {dc}"
        ctx["open_pos"] = safe("open_pos", lambda: tools.open_purchase_orders(db, realm, pid, dc), [])
        ctx["trend"] = safe("trend", lambda: tools.consumption_trend(db, realm, pid, dc), {"trend": "unknown"})
        ctx["memories"] = (safe("semantic_memory", lambda: runtime.memory.recall(AGENT_ID, "semantic", query, 3), [])
                           + safe("episodic_memory", lambda: runtime.memory.recall(AGENT_ID, "episodic", query, 3), []))
        ctx["recent"] = safe("short_term_memory", lambda: runtime.memory.recent_short_term(
            AGENT_ID, {"product_id": pid, "dc_id": dc}), [])
        ctx["procedures"] = safe("procedures", lambda: runtime.procedures.retrieve(AGENT_ID, query, 3), [])
        ctx["history"] = safe("supplier_history", lambda: tools.supplier_history(db, realm, pid), None)
        update: dict[str, Any] = {"context": ctx, "degraded": degraded, "trace": ["gather_context"]}
        if not any(o["eligible"] for o in ctx["offers"]):
            update["escalation_reason"] = f"no eligible supplier offers {pid} ({category or 'unknown category'})"
        return update

    def after_gather(state: ReorderState) -> str:
        return "escalate" if state.get("escalation_reason") else "draft_recommendation"

    def prompt_for(state: ReorderState) -> tuple[str, dict[str, Any]]:
        alert, a, ctx = state["alert"], state["assessment"], state.get("context", {})
        product = ctx.get("product", {})
        alert_view = {k: alert.get(k) for k in ("alert_id", "product_id", "dc_id", "source", "rejection_count",
                                                 "created_at")}
        alert_view.update(product_name=product.get("name"), category=ctx.get("category"))
        offers = [_dump({k: v for k, v in o.items()}) for o in ctx.get("offers", [])]
        rules = format_rules(ctx.get("procedures", [])).splitlines()
        recent = [f"[{m.get('memory_id')}] (recent) {m.get('content')}" for m in ctx.get("recent", [])]
        memories = [f"[{m.get('memory_id')}] {m.get('content')}" for m in ctx.get("memories", [])]
        sections = [
            Section("offers", offers, 90),
            Section("rules", rules, 80),
            Section("trend", [_dump(ctx.get("trend", {}))], 70),
            Section("recent", recent, 60),
            Section("memories", memories, 40),
        ]
        fitted, report = fit_sections(sections, settings.context_token_budget)
        prior = ""
        if state.get("validation_errors"):
            prior = ("## Your previous draft failed validation\n"
                     f"Previous draft: {_dump(state.get('recommendation'))}\n"
                     + "\n".join(f"- {e}" for e in state["validation_errors"])
                     + "\nFix every issue in the new draft.")
        memory_text = "\n".join(p for p in (fitted["recent"], fitted["memories"]) if p)
        prompt = render(
            load_prompt("reorder", "recommend"),
            alert=_dump(alert_view),
            inventory=_dump({**a, "open_purchase_orders": ctx.get("open_pos", [])}),
            offers=untrusted("context", fitted["offers"] or "(no offers)"),
            trend=fitted["trend"] or "(no consumption history)",
            rules=fitted["rules"] or "(no active rules)",
            memories=untrusted("memory", memory_text or "(none)"),
            prior_errors=prior,
        )
        manifest = build_manifest(
            sources=[
                {"name": "inventory", "count": 1, "always": True},
                {"name": "supplier_offers", "count": len(ctx.get("offers", []))},
                {"name": "open_purchase_orders", "count": len(ctx.get("open_pos", []))},
                {"name": "consumption_history", "count": ctx.get("trend", {}).get("samples", 0),
                 "trend": ctx.get("trend", {}).get("trend")},
                {"name": "procedures", "count": len(ctx.get("procedures", [])),
                 "ids": [r.get("rule_id") for r in ctx.get("procedures", [])]},
                {"name": "short_term_memory", "count": len(ctx.get("recent", []))},
                {"name": "long_term_memory", "count": len(ctx.get("memories", [])),
                 "ids": [m.get("memory_id") for m in ctx.get("memories", [])]},
            ],
            budget=report,
            guardrails=GUARDRAILS,
            degraded=list(state.get("degraded") or []),
            assessment=a,
        )
        return prompt, manifest

    @node("draft_recommendation")
    def draft_recommendation(state: ReorderState) -> dict[str, Any]:
        prompt, manifest = prompt_for(state)
        attempts = state.get("attempts", 0) + 1
        try:
            result = runtime.get_llm().structured(system_prompt("reorder"), prompt, Recommendation)
        except StructuredOutputError as exc:
            return {"attempts": attempts, "recommendation": None, "manifest": manifest,
                    "validation_errors": [f"output did not match the schema: {exc}"[:500]],
                    "trace": ["draft_recommendation"]}
        return {"attempts": attempts, "recommendation": result.value.model_dump(), "usage": result.usage,
                "manifest": manifest, "trace": ["draft_recommendation"]}

    @node("validate")
    def validate(state: ReorderState) -> dict[str, Any]:
        rec = state.get("recommendation")
        if rec is None:
            return {"order": None, "trace": ["validate"]}
        ctx = state.get("context", {})
        vctx = {"offers": ctx.get("offers", []), "category": ctx.get("category", ""),
                "coverage_gap": state["assessment"]["coverage_gap"]}
        errors = validate_recommendation(rec, vctx)
        order = None if errors else build_order(rec, vctx, state["assessment"]["expedite"])
        decision = compute_order_decision(order, settings, history=ctx.get("history"),
                                          degraded=list(state.get("degraded") or [])) if order else None
        update: dict[str, Any] = {"validation_errors": errors, "order": order, "decision": decision,
                                  "trace": ["validate"]}
        if errors:
            update["degraded"] = [f"validation_failed:attempt_{state.get('attempts', 0)}"]
        return update

    def after_validate(state: ReorderState) -> str:
        if state.get("order") and not state.get("validation_errors"):
            return "decide_policy"
        return "draft_recommendation" if state.get("attempts", 0) < MAX_DRAFT_ATTEMPTS else "escalate"

    @node("decide_policy")
    def decide_policy(state: ReorderState, config: RunnableConfig) -> dict[str, Any]:
        order, alert, decision = state["order"] or {}, state["alert"], state["decision"] or {}
        thread_id = thread_id_of(config)
        req = ApprovalRequest(
            # One approval per run: claimed_at changes on every claim, so a requeued alert never reuses
            # an approval that was already rejected, expired or failed.
            approval_id=approval_id_for(AGENT_ID, alert["alert_id"], int(alert.get("rejection_count", 0)),
                                        alert.get("claimed_at")),
            agent_id=AGENT_ID,
            kind="purchase_order",
            title=f"PO {order['quantity']:,} × {alert['product_id']} → {alert['dc_id']} from {order['supplier_name']}",
            summary="\n".join(p for p in [order.get("rationale", ""),
                                          f"Review: {decision['review_reason']}" if decision["review_reason"] else "",
                                          "Expedite requested." if order.get("expedite") else ""] if p),
            amount_usd=order["total_cost"],
            thread_id=thread_id,
            payload={"alert_id": alert["alert_id"], "product_id": alert["product_id"], "dc_id": alert["dc_id"],
                     **order},
        )
        if decision["auto_approve"]:
            approval = runtime.approvals.auto_approve(req, decision["policy"])
            return {"approval": approval, "trace": ["decide_policy"]}
        runtime.approvals.request(req)
        answer = ApprovalDecision.model_validate(interrupt(req.model_dump()))
        approval = runtime.approvals.record_decision(req.approval_id, answer)
        return {"approval": approval, "trace": ["decide_policy"]}

    @node("apply_order")
    def apply_order(state: ReorderState) -> dict[str, Any]:
        approval, order, alert = state.get("approval") or {}, state["order"] or {}, state["alert"]
        if approval.get("status") in {"approved", "executed"}:
            manifest = {**state.get("manifest", {}), "nodes": [*state.get("trace", []), "apply_order"],
                        "recommendation": state.get("recommendation"), "order": order,
                        "decision": state.get("decision"), "approval_id": approval.get("approval_id"),
                        "attempts": state.get("attempts")}
            category = state.get("context", {}).get("category", "")
            result = apply_purchase_order(
                runtime, alert, order, approval, manifest,
                recheck=lambda session: tools.recheck_order(db, realm, alert, order, category, session))
            if result.get("recheck"):
                return {**order_superseded(alert["alert_id"], approval, result["recheck"]),
                        "trace": ["apply_order"]}
            po = result["po"] or {}
            runtime.approvals.mark_executed(approval["approval_id"], {"po_id": po.get("po_id"),
                                                                      "created": result["created"]})
            return {"po": po, "manifest": manifest, "trace": ["apply_order"],
                    "outcome": {"status": "processed", "po_id": po.get("po_id"), "created": result["created"]}}
        return {**requeue_after_rejection(alert["alert_id"], approval), "trace": ["apply_order"]}

    def order_superseded(alert_id: str, approval: dict[str, Any], checked: dict[str, Any]) -> dict[str, Any]:
        """The approved order no longer fits current data: write nothing and say why."""
        reason = "; ".join(checked["reasons"])
        runtime.approvals.mark_failed(approval["approval_id"], f"not ordered: {reason}")
        now = utcnow()
        if checked["covered"]:
            db[C.REORDER_ALERTS].update_one(
                {"realm_id": realm, "alert_id": alert_id, "status": {"$ne": "processed"}},
                {"$set": {"status": "processed", "resolution": "covered", "processed_at": now, "updated_at": now},
                 "$push": {"events": event("processed", AGENT_ID, f"approved order not placed: {reason}")}})
            return {"outcome": {"status": "covered", "note": reason}}
        # Facts changed: run again on fresh data, which goes through the approval policy from the start.
        db[C.REORDER_ALERTS].update_one(
            {"realm_id": realm, "alert_id": alert_id, "status": {"$ne": "processed"}},
            {"$set": {"status": "pending", "updated_at": now},
             "$push": {"events": event("pending", AGENT_ID, f"approved order not placed: {reason}")}})
        return {"outcome": {"status": "superseded", "note": reason}}

    def requeue_after_rejection(alert_id: str, approval: dict[str, Any]) -> dict[str, Any]:
        current = db[C.REORDER_ALERTS].find_one({"realm_id": realm, "alert_id": alert_id}, {"_id": 0}) or {}
        approval_id, note = approval.get("approval_id"), approval.get("note", "")
        by = approval.get("decided_by", "approver")
        if current.get("last_rejected_approval_id") == approval_id:  # re-run of this node: already applied
            count = int(current.get("rejection_count", 0))
            return {"outcome": {"status": "escalated" if current.get("status") == "escalated" else "requeued",
                                "rejection_count": count, "note": note}}
        count = int(current.get("rejection_count", 0)) + 1
        status = "escalated" if count >= settings.reorder_max_rejections else "pending"
        db[C.REORDER_ALERTS].update_one(
            {"realm_id": realm, "alert_id": alert_id, "rejection_count": current.get("rejection_count", 0),
             "last_rejected_approval_id": {"$ne": approval_id}},
            {"$set": {"status": status, "rejection_count": count, "last_rejected_approval_id": approval_id,
                      "updated_at": utcnow()},
             "$push": {"events": event(status, by, f"rejected ({count}/{settings.reorder_max_rejections}): {note}"
                                       .strip().rstrip(":"))}},
        )
        return {"outcome": {"status": "escalated" if status == "escalated" else "requeued",
                            "rejection_count": count, "note": note}}

    @node("write_memories", isolate=True)
    def write_memories(state: ReorderState) -> dict[str, Any]:
        order, approval, alert = state.get("order") or {}, state.get("approval") or {}, state["alert"]
        outcome = state.get("outcome") or {}
        if not order or not approval or outcome.get("status") in {"covered", "superseded"}:
            return {"trace": ["write_memories"]}
        approved = outcome.get("status") == "processed"
        key = approval.get("approval_id")
        by, note = approval.get("decided_by", "approver"), approval.get("note", "")
        pid, dc, sid = alert["product_id"], alert["dc_id"], order["supplier_id"]
        meta = {"product_id": pid, "dc_id": dc, "supplier_id": sid, "decision": "approved" if approved else "rejected"}
        what = (f"{order['quantity']:,} × {pid} at {dc} from {order['supplier_name']} ({sid}) at "
                f"${order['unit_price']:.2f}, total ${order['total_cost']:,.2f}")
        runtime.memory.remember_safely(
            AGENT_ID, "short_term",
            f"{'Approved' if approved else 'Rejected'} by {by}: {what}." + (f" Note: {note}" if note else ""),
            metadata=meta, key=key)
        if approved:
            how = "auto-approved by policy" if by == "policy" else f"approved by {by}"
            episode = (f"Reorder {pid} at {dc}: ordered {order['quantity']:,} units from {order['supplier_name']} "
                       f"({sid}) at ${order['unit_price']:.2f}, {how}. PO {outcome.get('po_id')}.")
        else:
            episode = (f"Reorder {pid} at {dc}: draft of {order['quantity']:,} units from {order['supplier_name']} "
                       f"({sid}) was rejected by {by}" + (f": {note}" if note else ".") )
        runtime.memory.remember_safely(AGENT_ID, "episodic", episode,
                                       metadata={**meta, "outcome": "approved" if approved else "rejected"}, key=key)
        if by != "policy" and order.get("applied_rule_ids"):
            runtime.procedures.reward(order["applied_rule_ids"], 0.5 if approved else -0.5, key=key)
        return {"trace": ["write_memories"]}

    @node("escalate")
    def escalate(state: ReorderState) -> dict[str, Any]:
        reason = state.get("escalation_reason") or (
            f"no valid recommendation after {state.get('attempts', 0)} attempts: "
            + "; ".join(state.get("validation_errors") or ["unknown error"]))
        set_alert(state["alert_id"], "escalated", AGENT_ID, reason[:1000], escalation_reason=reason[:1000])
        return {"outcome": {"status": "escalated", "reason": reason}, "trace": ["escalate"]}

    g = StateGraph(ReorderState)
    for name, fn in [("assess_alert", assess_alert), ("finalize", finalize), ("gather_context", gather_context),
                     ("draft_recommendation", draft_recommendation), ("validate", validate),
                     ("decide_policy", decide_policy), ("apply_order", apply_order),
                     ("write_memories", write_memories), ("escalate", escalate)]:
        g.add_node(name, fn)
    g.add_edge(START, "assess_alert")
    g.add_conditional_edges("assess_alert", after_assess, ["finalize", "gather_context"])
    g.add_conditional_edges("gather_context", after_gather, ["escalate", "draft_recommendation"])
    g.add_edge("draft_recommendation", "validate")
    g.add_conditional_edges("validate", after_validate, ["decide_policy", "draft_recommendation", "escalate"])
    g.add_edge("decide_policy", "apply_order")
    g.add_edge("apply_order", "write_memories")
    g.add_edge("finalize", END)
    g.add_edge("write_memories", END)
    g.add_edge("escalate", END)
    return g.compile(checkpointer=runtime.checkpointer)
