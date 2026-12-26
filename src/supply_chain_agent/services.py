"""Cross-agent operations shared by the API, MCP server and CLI."""

from datetime import timedelta
from typing import Any

import structlog

from supply_chain_agent.agents.base import ThreadNotWaiting, config_for, waiting_approval_id
from supply_chain_agent.agents.registry import graph_of, releaser, resumer
from supply_chain_agent.core.approvals import ApprovalDecision
from supply_chain_agent.core.bootstrap import doctor_report
from supply_chain_agent.core.db import C
from supply_chain_agent.core.runtime import Runtime
from supply_chain_agent.core.time import utcnow
from supply_chain_agent.domain import carriers
from supply_chain_agent.domain.seed import seed

log = structlog.get_logger()


class ConflictError(RuntimeError):
    pass


def decide_approval(runtime: Runtime, approval_id: str, decision: ApprovalDecision) -> dict[str, Any]:
    """Resume the agent thread waiting on this approval, or apply a thread-less approval directly."""
    approval = runtime.approvals.get(approval_id)
    if approval is None:
        raise LookupError(f"approval {approval_id!r} not found")
    if approval["status"] == "pending" and approval.get("expires_at") and approval["expires_at"] < utcnow():
        expire_approval(runtime, approval, "no decision before the deadline")
        raise ConflictError(f"approval {approval_id!r} expired")
    if approval["status"] != "pending":
        raise ConflictError(f"approval {approval_id!r} is already {approval['status']}")
    if approval.get("thread_id"):
        try:
            turn = resumer(approval["agent_id"])(runtime, approval["thread_id"], decision)
        except ThreadNotWaiting as exc:
            expire_approval(runtime, approval, "the agent's saved progress is gone")
            raise ConflictError(f"approval {approval_id!r} expired: {exc}") from exc
        return {"approval": runtime.approvals.get(approval_id), "turn": turn.model_dump()}
    if approval["kind"] != "procedure":
        raise ConflictError(f"approval {approval_id!r} has no thread to resume")
    stored = runtime.approvals.decide_once(approval_id, decision)
    if stored is None:
        current = runtime.approvals.get(approval_id) or {}
        raise ConflictError(f"approval {approval_id!r} is already {current.get('status')}")
    # Act on the stored decision, never on the request: only the request that won decide_once gets here.
    rule_id = stored["payload"]["rule_id"]
    status = "active" if stored["status"] == "approved" else "rejected"
    runtime.procedures.set_status(rule_id, status, stored["decided_by"], expected=("proposed",))
    if status == "active":
        runtime.approvals.mark_executed(approval_id, {"rule_id": rule_id, "status": status})
    return {"approval": runtime.approvals.get(approval_id), "rule": runtime.procedures.get(rule_id)}


def expire_approval(runtime: Runtime, approval: dict[str, Any], reason: str) -> bool:
    """Expire a pending approval and free whatever it was holding (e.g. a reorder alert)."""
    expired = runtime.approvals.expire(approval["approval_id"], reason)
    if expired is None:
        return False
    release = releaser(approval["agent_id"]) if approval.get("agent_id") else None
    if release:
        release(runtime, expired)
    log.warning("approval_expired", approval_id=approval["approval_id"], agent=approval.get("agent_id"),
                reason=reason)
    return True


def expire_overdue_approvals(runtime: Runtime, limit: int = 100) -> int:
    return sum(expire_approval(runtime, a, "no decision before the deadline")
               for a in runtime.approvals.overdue(limit))


def finish_decided_approvals(runtime: Runtime, older_than_minutes: int = 5, limit: int = 50) -> int:
    """Resume threads whose approval was decided but whose run never finished (crash after the decision)."""
    finished = 0
    for approval in runtime.approvals.unfinished(timedelta(minutes=older_than_minutes), limit):
        approval_id, thread_id = approval["approval_id"], approval["thread_id"]
        state = graph_of(runtime, approval["agent_id"]).get_state(config_for(thread_id))
        if state.next and waiting_approval_id(state) == approval_id:
            decision = ApprovalDecision(approved=approval["status"] == "approved",
                                        decided_by=approval.get("decided_by") or "approver",
                                        note=approval.get("note") or "")
            try:
                turn = resumer(approval["agent_id"])(runtime, thread_id, decision)
            except ThreadNotWaiting:
                pass
            except Exception:
                log.exception("approval_finish_failed", approval_id=approval_id, thread_id=thread_id)
                continue
            else:
                finished += 1
                log.warning("approval_finished_after_crash", approval_id=approval_id, status=turn.status)
        runtime.approvals.close_thread(approval_id)
    return finished


def approval_maintenance(runtime: Runtime) -> dict[str, int]:
    return {"expired": expire_overdue_approvals(runtime), "finished": finish_decided_approvals(runtime)}


def _scope(runtime: Runtime) -> dict[str, str]:
    return {"realm_id": runtime.realm_id}


def list_docs(runtime: Runtime, collection: str, query: dict[str, Any] | None = None, *,
              sort: list[tuple[str, int]] | None = None, limit: int = 100) -> list[dict[str, Any]]:
    cursor = runtime.db[collection].find({**_scope(runtime), **(query or {})}, {"_id": 0})
    if sort:
        cursor = cursor.sort(sort)
    return list(cursor.limit(min(limit, 500)))


def shipments(runtime: Runtime) -> list[dict[str, Any]]:
    return list_docs(runtime, C.SHIPMENTS, sort=[("eta", 1)])


def suppliers(runtime: Runtime, product_id: str | None = None) -> list[dict[str, Any]]:
    return list_docs(runtime, C.SUPPLIERS, {"product_ids": product_id} if product_id else None,
                     sort=[("supplier_id", 1)])


def carrier_options(runtime: Runtime, lane_id: str, weight_lb: float | None = None,
                    cold_chain: bool = False) -> dict[str, Any]:
    options = carriers.carrier_options(runtime.db, runtime.realm_id, lane_id, weight_lb=weight_lb,
                                       cold_chain=cold_chain)
    if weight_lb:
        for opt in options:
            opt["estimated_cost_usd"] = carriers.estimate_cost(opt, weight_lb)
    result: dict[str, Any] = {"lane_id": lane_id, "options": options}
    if not options and "-" in lane_id:
        origin, dest = lane_id.split("-", 1)
        result["alternative_routes"] = carriers.routes(runtime.db, runtime.realm_id, origin, dest)
    return result


def overview(runtime: Runtime) -> dict[str, Any]:
    db, scope = runtime.db, _scope(runtime)
    return {
        "pending_approvals": db[C.APPROVALS].count_documents({**scope, "status": "pending"}),
        "open_alerts": db[C.REORDER_ALERTS].count_documents(
            {**scope, "status": {"$in": ["pending", "processing", "awaiting_approval"]}}),
        "escalated_alerts": db[C.REORDER_ALERTS].count_documents({**scope, "status": "escalated"}),
        "delayed_shipments": db[C.SHIPMENTS].count_documents(
            {**scope, "status": {"$in": ["delayed", "temperature_hold"]}}),
        "open_returns": db[C.RETURNS].count_documents({**scope, "status": {"$in": ["escalated", "awaiting_approval"]}}),
        "active_rules": db[C.PROCEDURES].count_documents({**scope, "status": "active"}),
        "proposed_rules": db[C.PROCEDURES].count_documents({**scope, "status": "proposed"}),
        "circuit": runtime.breaker.status(),
    }


def readiness(runtime: Runtime) -> list[dict[str, Any]]:
    return doctor_report(runtime.settings, runtime.db)


def reset_demo(runtime: Runtime) -> dict[str, int]:
    return seed(runtime.db, runtime.settings, reset=True)
