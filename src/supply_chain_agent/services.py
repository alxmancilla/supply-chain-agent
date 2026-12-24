"""Cross-agent operations shared by the API, MCP server and CLI."""

from typing import Any

from supply_chain_agent.agents.registry import resumer
from supply_chain_agent.core.approvals import ApprovalDecision
from supply_chain_agent.core.bootstrap import doctor_report
from supply_chain_agent.core.db import C
from supply_chain_agent.core.runtime import Runtime
from supply_chain_agent.domain import carriers
from supply_chain_agent.domain.seed import seed


class ConflictError(RuntimeError):
    pass


def decide_approval(runtime: Runtime, approval_id: str, decision: ApprovalDecision) -> dict[str, Any]:
    """Resume the agent thread waiting on this approval, or apply a thread-less approval directly."""
    approval = runtime.approvals.get(approval_id)
    if approval is None:
        raise LookupError(f"approval {approval_id!r} not found")
    if approval["status"] != "pending":
        raise ConflictError(f"approval {approval_id!r} is already {approval['status']}")
    if approval.get("thread_id"):
        turn = resumer(approval["agent_id"])(runtime, approval["thread_id"], decision)
        return {"approval": runtime.approvals.get(approval_id), "turn": turn.model_dump()}
    if approval["kind"] != "procedure":
        raise ConflictError(f"approval {approval_id!r} has no thread to resume")
    runtime.approvals.record_decision(approval_id, decision)
    rule_id = approval["payload"]["rule_id"]
    status = "active" if decision.approved else "rejected"
    runtime.procedures.set_status(rule_id, status, decision.decided_by)
    if decision.approved:
        runtime.approvals.mark_executed(approval_id, {"rule_id": rule_id, "status": status})
    return {"approval": runtime.approvals.get(approval_id), "rule": runtime.procedures.get(rule_id)}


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
