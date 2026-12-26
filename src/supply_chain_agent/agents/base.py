"""Common turn execution for every agent graph: invoke/resume, interrupt detection, run audit."""

from collections.abc import Callable
from typing import Any, Literal

from langgraph.types import Command
from pydantic import BaseModel, Field

from supply_chain_agent.core.approvals import ApprovalDecision
from supply_chain_agent.core.graphing import interrupts_of
from supply_chain_agent.core.observability import record_run
from supply_chain_agent.core.runtime import Runtime

TurnStatus = Literal["completed", "awaiting_approval", "failed"]


class TurnResult(BaseModel):
    agent_id: str
    thread_id: str
    status: TurnStatus
    answer: str = ""
    approval: dict[str, Any] | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    degraded: list[str] = Field(default_factory=list)
    latency_ms: dict[str, float] = Field(default_factory=dict)
    usage: dict[str, int] = Field(default_factory=dict)


Summarizer = Callable[[dict[str, Any]], tuple[str, dict[str, Any]]]


def config_for(thread_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": thread_id}}


def thread_id_of(config: dict[str, Any] | None) -> str:
    return str(((config or {}).get("configurable") or {}).get("thread_id", ""))


def run_turn(runtime: Runtime, agent_id: str, graph: Any, thread_id: str, payload: Any,
             summarize: Summarizer) -> TurnResult:
    result = graph.invoke(payload, config_for(thread_id))
    pending = interrupts_of(result)
    state = dict(result)
    answer, data = summarize(state)
    turn = TurnResult(
        agent_id=agent_id,
        thread_id=thread_id,
        status="awaiting_approval" if pending else "completed",
        answer=answer,
        approval=pending[0] if pending else None,
        data=data,
        degraded=list(state.get("degraded") or []),
        latency_ms=dict(state.get("latency_ms") or {}),
        usage=dict(state.get("usage") or {}),
    )
    record_run(runtime.db, runtime.realm_id, agent_id, thread_id, status=turn.status, latency_ms=turn.latency_ms,
               usage=turn.usage, degraded=turn.degraded,
               summary={"answer": answer[:2000], "approval_id": (turn.approval or {}).get("approval_id")})
    return turn


class ThreadNotWaiting(LookupError):
    """The thread has no pending work: it finished, or its saved progress expired."""


def waiting_approval_id(state: Any) -> str | None:
    """The approval a thread is paused on, or that its unfinished run belongs to (after a crash)."""
    for task in getattr(state, "tasks", ()) or ():
        for intr in getattr(task, "interrupts", ()) or ():
            value = getattr(intr, "value", None)
            if isinstance(value, dict) and value.get("approval_id"):
                return str(value["approval_id"])
    return ((getattr(state, "values", None) or {}).get("approval") or {}).get("approval_id")


def _interrupted(state: Any) -> bool:
    return any(getattr(t, "interrupts", None) for t in getattr(state, "tasks", ()) or ())


def resume_turn(runtime: Runtime, agent_id: str, graph: Any, thread_id: str, decision: ApprovalDecision,
                summarize: Summarizer) -> TurnResult:
    """Deliver a decision to a paused thread, or finish a run that crashed after the decision."""
    state = graph.get_state(config_for(thread_id))
    if not state.next:
        raise ThreadNotWaiting(f"thread {thread_id!r} of agent {agent_id!r} is not waiting for approval")
    payload = Command(resume=decision.model_dump()) if _interrupted(state) else None
    return run_turn(runtime, agent_id, graph, thread_id, payload, summarize)
