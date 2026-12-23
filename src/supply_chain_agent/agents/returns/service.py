from typing import Any
from uuid import uuid4

from supply_chain_agent.agents.base import TurnResult, resume_turn, run_turn
from supply_chain_agent.agents.returns.analytics import answer_question, root_cause
from supply_chain_agent.agents.returns.feedback import record_feedback
from supply_chain_agent.agents.returns.graph import AGENT_ID, build_graph, initial_state, source_ids, thread_id_for
from supply_chain_agent.agents.returns.schemas import ReturnRequest
from supply_chain_agent.core.approvals import ApprovalDecision
from supply_chain_agent.core.db import C
from supply_chain_agent.core.runtime import Runtime

__all__ = ["answer_question", "get_return", "graph", "list_returns", "record_feedback", "resume", "root_cause",
           "submit_return"]

_SUMMARY_FIELDS = ("return_id", "facility_id", "order_id", "product_id", "product_name", "lot_id", "supplier_id",
                   "category", "decision", "disposition", "status", "order_value", "approval_id", "created_at",
                   "updated_at")


def summarize(state: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    cls = state.get("classification") or {}
    tri = state.get("triage") or {}
    disp = state.get("disposition") or {}
    record = state.get("record") or {}
    ctx = state.get("context") or {}
    rid = state.get("return_id", "")
    status = record.get("status", "")
    if status == "escalated":
        answer = (f"{rid}: {cls.get('category')} escalated to a returns specialist "
                  f"({', '.join(tri.get('flags', [])) or 'review required'}). Awaiting approval.")
    elif status == "rejected":
        answer = f"{rid}: {cls.get('category')} return rejected. {tri.get('reasoning', '')}".strip()
    else:
        answer = (f"{rid}: {cls.get('category')} → {tri.get('decision')} → {disp.get('disposition') or 'n/a'}. "
                  f"{disp.get('reason', '')}").strip()
    return answer, {
        "return": {k: record.get(k) for k in _SUMMARY_FIELDS} if record else {"return_id": rid},
        "classification": cls,
        "triage": tri,
        "disposition": disp or None,
        "path": disp.get("path"),
        "approval": state.get("approval"),
        "sources": source_ids(ctx),
        "context": {
            "facility_returns_30d": ctx.get("facility_returns_30d"),
            "supplier": {k: (ctx.get("supplier") or {}).get(k) for k in ("supplier_id", "name", "scorecard")},
            "similar_cases": [{"return_id": h.get("return_id"), "decision": h.get("decision"),
                               "disposition": h.get("disposition"), "outcome": h.get("outcome"),
                               "score": h.get("_score")} for h in ctx.get("similar_cases", [])],
            "rules": [{"rule_id": r.get("rule_id"), "rule": r.get("rule"), "weight": r.get("weight")}
                      for r in ctx.get("rules", [])],
        },
        "degraded": list(state.get("degraded") or []),
    }


def graph(runtime: Runtime) -> Any:
    return runtime.graph(AGENT_ID, build_graph)


def new_return_id() -> str:
    return f"RET-{uuid4().hex[:8].upper()}"


def submit_return(runtime: Runtime, req: ReturnRequest) -> TurnResult:
    return_id = new_return_id()
    return run_turn(runtime, AGENT_ID, graph(runtime), thread_id_for(return_id), initial_state(return_id, req),
                    summarize)


def resume(runtime: Runtime, thread_id: str, decision: ApprovalDecision) -> TurnResult:
    return resume_turn(runtime, AGENT_ID, graph(runtime), thread_id, decision, summarize)


def get_return(runtime: Runtime, return_id: str) -> dict[str, Any] | None:
    return runtime.db[C.RETURNS].find_one({"realm_id": runtime.realm_id, "return_id": return_id}, {"_id": 0})


def list_returns(runtime: Runtime, status: str | None = None, category: str | None = None,
                 limit: int = 50) -> list[dict[str, Any]]:
    query: dict[str, Any] = {"realm_id": runtime.realm_id}
    if status:
        query["status"] = status
    if category:
        query["category"] = category
    limit = max(1, min(int(limit), 500))
    return list(runtime.db[C.RETURNS].find(query, {"_id": 0}).sort("created_at", -1).limit(limit))
