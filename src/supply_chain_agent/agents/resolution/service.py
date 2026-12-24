from typing import Any

from supply_chain_agent.agents.base import TurnResult, resume_turn, run_turn
from supply_chain_agent.agents.resolution.graph import AGENT_ID, build_graph, turn_input
from supply_chain_agent.core.approvals import ApprovalDecision
from supply_chain_agent.core.runtime import Runtime


def summarize(state: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    evidence = state.get("evidence") or {}
    return state.get("answer", ""), {
        "intent": state.get("intent"),
        "entities": state.get("entities", {}),
        "citations": state.get("citations", []),
        "proposal": state.get("proposal"),
        "outcome": state.get("outcome"),
        "manifest": state.get("manifest", {}),
        "evidence": {
            "knowledge": [{"doc_id": h.get("doc_id"), "title": h.get("title"), "score": h.get("_score")}
                          for h in evidence.get("knowledge", [])],
            "procedures": [{"rule_id": r.get("rule_id"), "rule": r.get("rule"), "weight": r.get("weight")}
                           for r in evidence.get("procedures", [])],
            "memories": [{"memory_id": m.get("memory_id"), "content": m.get("content")}
                         for m in evidence.get("memories", []) + evidence.get("episodes", [])],
            "carriers": evidence.get("carriers", {}).get("options", []),
            "snapshot": evidence.get("snapshot"),
        },
    }


def graph(runtime: Runtime) -> Any:
    return runtime.graph(AGENT_ID, build_graph)


def chat(runtime: Runtime, thread_id: str, message: str) -> TurnResult:
    return run_turn(runtime, AGENT_ID, graph(runtime), thread_id, turn_input(message), summarize)


def resume(runtime: Runtime, thread_id: str, decision: ApprovalDecision) -> TurnResult:
    return resume_turn(runtime, AGENT_ID, graph(runtime), thread_id, decision, summarize)
