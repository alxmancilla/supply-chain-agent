"""Reorder service layer: claim → lock → run graph; resume approvals; list views; recovery."""

from datetime import timedelta
from typing import Any
from uuid import uuid4

import structlog
from pymongo import ReturnDocument

from supply_chain_agent.agents.base import TurnResult, resume_turn, run_turn
from supply_chain_agent.agents.reorder.graph import AGENT_ID, alert_of, build_graph, run_input, thread_for
from supply_chain_agent.agents.reorder.tools import days_of_stock
from supply_chain_agent.core.approvals import ApprovalDecision
from supply_chain_agent.core.db import C
from supply_chain_agent.core.llm import CircuitOpenError
from supply_chain_agent.core.locks import LockNotAcquired
from supply_chain_agent.core.observability import record_run
from supply_chain_agent.core.runtime import Runtime
from supply_chain_agent.core.time import event, utcnow

log = structlog.get_logger()

MAX_ERRORS = 3
REQUEUEABLE = ("human_review", "escalated")


def summarize(state: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    alert = state.get("alert") or {}
    order = state.get("order") or {}
    outcome = state.get("outcome") or {}
    decision = state.get("decision") or {}
    approval = state.get("approval") or {}
    target = f"{alert.get('product_id', '?')} at {alert.get('dc_id', '?')}"
    what = (f"{order.get('quantity', 0):,} × {target} from {order.get('supplier_name')} "
            f"(${order.get('total_cost', 0):,.2f})") if order else target
    status = outcome.get("status")
    if status == "processed":
        how = "auto-approved by policy" if approval.get("decided_by") == "policy" else \
            f"approved by {approval.get('decided_by', 'approver')}"
        answer = f"{outcome.get('po_id')}: {what}, {how}."
    elif status == "covered":
        answer = f"No order needed for {target}: {outcome.get('note', 'covered')}."
    elif status == "superseded":
        answer = f"Approved order {what} was not placed because {outcome.get('note')}; alert requeued."
    elif status == "requeued":
        answer = (f"Draft {what} rejected by {approval.get('decided_by', 'approver')}; alert requeued "
                  f"(rejection {outcome.get('rejection_count')}).")
    elif status == "escalated":
        why = outcome.get("reason") or outcome.get("note") or "limit reached"
        answer = f"Escalated {target} to a human planner: {why}"
    elif order:
        answer = f"Awaiting approval: {what} — {decision.get('review_reason') or 'review required'}."
    else:
        answer = f"Reorder run for {target} did not complete."
    return answer, {
        "alert": alert,
        "assessment": state.get("assessment"),
        "recommendation": state.get("recommendation"),
        "validation_errors": state.get("validation_errors", []),
        "attempts": state.get("attempts", 0),
        "order": state.get("order"),
        "decision": state.get("decision"),
        "approval": state.get("approval"),
        "po": state.get("po"),
        "outcome": state.get("outcome"),
        "manifest": state.get("manifest", {}),
    }


def graph(runtime: Runtime) -> Any:
    return runtime.graph(AGENT_ID, build_graph)


def _alerts(runtime: Runtime) -> Any:
    return runtime.db[C.REORDER_ALERTS]


def _lock_key(alert: dict[str, Any]) -> str:
    return f"reorder:{alert['product_id']}:{alert['dc_id']}"


def _transition(runtime: Runtime, alert_id: str, expected: str | tuple[str, ...] | None, status: str, actor: str,
                note: str = "", **fields: Any) -> dict[str, Any] | None:
    query: dict[str, Any] = {"realm_id": runtime.realm_id, "alert_id": alert_id}
    if expected:
        query["status"] = {"$in": list(expected)} if isinstance(expected, tuple) else expected
    before = _alerts(runtime).find_one_and_update(
        query,
        {"$set": {"status": status, "updated_at": utcnow(), **fields}, "$push": {"events": event(status, actor, note)}},
        projection={"_id": 0}, return_document=ReturnDocument.BEFORE,
    )
    if before is None:
        return None
    # BEFORE + re-read: the filter may reference the field being changed (mongomock re-applies it for AFTER).
    return _alerts(runtime).find_one({"realm_id": runtime.realm_id, "alert_id": alert_id}, {"_id": 0})


def claim_alert(runtime: Runtime, alert_id: str, worker_id: str) -> dict[str, Any] | None:
    """Atomically move one alert pending → processing. ``None`` if another worker got it first."""
    return _transition(runtime, alert_id, "pending", "processing", worker_id, "claimed",
                       claimed_by=worker_id, claimed_at=utcnow())


def _failed(runtime: Runtime, alert_id: str, answer: str, alert: dict[str, Any] | None = None) -> TurnResult:
    thread_id = thread_for(alert_id)
    record_run(runtime.db, runtime.realm_id, AGENT_ID, thread_id, status="failed", summary={"answer": answer[:2000]})
    return TurnResult(agent_id=AGENT_ID, thread_id=thread_id, status="failed", answer=answer,
                      data={"alert": alert or {}})


def _record_error(runtime: Runtime, alert_id: str, worker_id: str, exc: Exception) -> TurnResult:
    doc = _alerts(runtime).find_one_and_update(
        {"realm_id": runtime.realm_id, "alert_id": alert_id},
        {"$inc": {"error_count": 1}, "$set": {"last_error": f"{exc.__class__.__name__}: {exc}"[:500]}},
        projection={"_id": 0}, return_document=ReturnDocument.AFTER,
    ) or {}
    errors = int(doc.get("error_count", 0))
    status = "escalated" if errors >= MAX_ERRORS else "pending"
    note = f"error {errors}/{MAX_ERRORS}: {exc.__class__.__name__}"
    _transition(runtime, alert_id, None, status, worker_id, note)
    log.exception("reorder_failed", alert_id=alert_id, errors=errors, status=status)
    return _failed(runtime, alert_id, f"Processing {alert_id} failed ({note}); alert {status}.", doc)


def process_alert(runtime: Runtime, alert_id: str, worker_id: str | None = None) -> TurnResult:
    """Claim, lock the (product, DC) pair and run the graph. Never raises for business-level failures."""
    worker_id = worker_id or f"worker-{uuid4().hex[:8]}"
    alert = claim_alert(runtime, alert_id, worker_id)
    if alert is None:
        current = _alerts(runtime).find_one({"realm_id": runtime.realm_id, "alert_id": alert_id}, {"_id": 0})
        why = "not found" if current is None else f"status is {current.get('status')!r}"
        return _failed(runtime, alert_id, f"Alert {alert_id} is not claimable ({why}).", current)
    if runtime.breaker.status()["open"]:
        alert = _transition(runtime, alert_id, "processing", "human_review", worker_id, "LLM circuit open")
        return _failed(runtime, alert_id, "LLM circuit breaker is open; alert routed to human review.", alert)
    thread_id = thread_for(alert_id)
    try:
        with runtime.locks.hold(_lock_key(alert), holder=worker_id):
            turn = run_turn(runtime, AGENT_ID, graph(runtime), thread_id, run_input(alert_id), summarize)
    except LockNotAcquired:
        _transition(runtime, alert_id, "processing", "pending", worker_id, "resource busy; requeued")
        return _failed(runtime, alert_id, f"{_lock_key(alert)} is locked by another worker; alert requeued.", alert)
    except CircuitOpenError:
        alert = _transition(runtime, alert_id, "processing", "human_review", worker_id, "LLM circuit open")
        return _failed(runtime, alert_id, "LLM circuit breaker opened; alert routed to human review.", alert)
    except Exception as exc:
        return _record_error(runtime, alert_id, worker_id, exc)
    if turn.status == "awaiting_approval":
        _transition(runtime, alert_id, "processing", "awaiting_approval", AGENT_ID,
                    (turn.approval or {}).get("title", ""), approval_id=(turn.approval or {}).get("approval_id"))
    return turn


def resume(runtime: Runtime, thread_id: str, decision: ApprovalDecision) -> TurnResult:
    alert_id = alert_of(thread_id)
    alert = _alerts(runtime).find_one({"realm_id": runtime.realm_id, "alert_id": alert_id}, {"_id": 0})
    if alert is None:
        raise LookupError(f"alert {alert_id!r} not found")
    with runtime.locks.hold(_lock_key(alert)):
        return resume_turn(runtime, AGENT_ID, graph(runtime), thread_id, decision, summarize)


def release_expired(runtime: Runtime, approval: dict[str, Any]) -> None:
    """An approval expired: escalate its alert so a planner sees it and new alerts can open for the item."""
    alert_id = (approval.get("payload") or {}).get("alert_id")
    if alert_id:
        reason = f"approval {approval['approval_id']} expired without a decision"
        _alerts(runtime).update_one(
            {"realm_id": runtime.realm_id, "alert_id": alert_id, "status": "awaiting_approval",
             "approval_id": approval["approval_id"]},
            {"$set": {"status": "escalated", "escalation_reason": reason, "updated_at": utcnow()},
             "$push": {"events": event("escalated", "system", reason)}})


def requeue_alert(runtime: Runtime, alert_id: str, actor: str = "planner") -> dict[str, Any] | None:
    """Send an escalated / human-review alert back to the agent with fresh counters."""
    return _transition(runtime, alert_id, REQUEUEABLE, "pending", actor, "requeued by human",
                       error_count=0, rejection_count=0)


def list_alerts(runtime: Runtime, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    query: dict[str, Any] = {"realm_id": runtime.realm_id}
    if status:
        query["status"] = status
    return list(_alerts(runtime).find(query, {"_id": 0}).sort("created_at", -1).limit(limit))


def list_purchase_orders(runtime: Runtime, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    query: dict[str, Any] = {"realm_id": runtime.realm_id}
    if status:
        query["status"] = status
    return list(runtime.db[C.PURCHASE_ORDERS].find(query, {"_id": 0}).sort("created_at", -1).limit(limit))


def inventory_view(runtime: Runtime) -> list[dict[str, Any]]:
    rows = []
    for inv in runtime.db[C.INVENTORY].find({"realm_id": runtime.realm_id}, {"_id": 0}).sort(
            [("product_id", 1), ("dc_id", 1)]):
        inv["days_of_stock"] = days_of_stock(inv.get("on_hand", 0), float(inv.get("daily_use") or 0))
        inv["below_rop"] = inv.get("on_hand", 0) + inv.get("on_order", 0) < inv.get("reorder_point", 0)
        rows.append(inv)
    return rows


def drain_pending(runtime: Runtime, limit: int = 20, worker_id: str | None = None) -> list[TurnResult]:
    """Process pending alerts oldest first (startup catch-up and polling fallback)."""
    cursor = _alerts(runtime).find({"realm_id": runtime.realm_id, "status": "pending"}, {"_id": 0, "alert_id": 1})
    ids = [a["alert_id"] for a in cursor.sort("created_at", 1).limit(limit)]
    return [process_alert(runtime, alert_id, worker_id) for alert_id in ids]


def recover_stale(runtime: Runtime, older_than_minutes: int = 15) -> int:
    """Return alerts stuck in ``processing`` (a worker died mid-run) to ``pending``."""
    cutoff = utcnow() - timedelta(minutes=older_than_minutes)
    result = _alerts(runtime).update_many(
        {"realm_id": runtime.realm_id, "status": "processing", "claimed_at": {"$lt": cutoff}},
        {"$set": {"status": "pending", "updated_at": utcnow()},
         "$push": {"events": event("pending", "recovery", f"stale processing > {older_than_minutes} min")}},
    )
    if result.modified_count:
        log.warning("reorder_recovered_stale", count=result.modified_count)
    return result.modified_count
