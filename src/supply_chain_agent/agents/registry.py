"""Maps an agent id to its ``resume(runtime, thread_id, decision)`` so one approvals inbox serves all agents."""

from collections.abc import Callable
from importlib import import_module
from typing import Any

from supply_chain_agent.agents.base import TurnResult
from supply_chain_agent.core.approvals import ApprovalDecision
from supply_chain_agent.core.runtime import Runtime

Resumer = Callable[[Runtime, str, ApprovalDecision], TurnResult]
Releaser = Callable[[Runtime, dict[str, Any]], None]

_SERVICES = {
    "resolution": "supply_chain_agent.agents.resolution.service",
    "reorder": "supply_chain_agent.agents.reorder.service",
    "returns": "supply_chain_agent.agents.returns.service",
}


def _service(agent_id: str) -> Any:
    if agent_id not in _SERVICES:
        raise KeyError(f"unknown agent {agent_id!r}")
    return import_module(_SERVICES[agent_id])


def resumer(agent_id: str) -> Resumer:
    return _service(agent_id).resume


def graph_of(runtime: Runtime, agent_id: str) -> Any:
    return _service(agent_id).graph(runtime)


def releaser(agent_id: str) -> Releaser | None:
    """``release_expired(runtime, approval)`` frees what an expired approval was holding, if the agent has one."""
    return getattr(_service(agent_id), "release_expired", None)
