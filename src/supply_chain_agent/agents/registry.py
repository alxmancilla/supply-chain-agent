"""Maps an agent id to its ``resume(runtime, thread_id, decision)`` so one approvals inbox serves all agents."""

from collections.abc import Callable
from importlib import import_module

from supply_chain_agent.agents.base import TurnResult
from supply_chain_agent.core.approvals import ApprovalDecision
from supply_chain_agent.core.runtime import Runtime

Resumer = Callable[[Runtime, str, ApprovalDecision], TurnResult]

_SERVICES = {
    "resolution": "supply_chain_agent.agents.resolution.service",
    "reorder": "supply_chain_agent.agents.reorder.service",
    "returns": "supply_chain_agent.agents.returns.service",
}


def resumer(agent_id: str) -> Resumer:
    if agent_id not in _SERVICES:
        raise KeyError(f"unknown agent {agent_id!r}")
    return import_module(_SERVICES[agent_id]).resume
