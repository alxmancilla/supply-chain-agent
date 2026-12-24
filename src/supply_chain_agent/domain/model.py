"""Shared healthcare-distribution vocabulary used by every agent."""

from typing import Literal

ProductCategory = Literal["pharmaceutical", "cold_chain", "medical_surgical", "laboratory", "ppe"]

# Categories that may only be sourced from FDA-registered suppliers.
FDA_REQUIRED_CATEGORIES: frozenset[str] = frozenset({"pharmaceutical", "cold_chain", "laboratory"})

# Categories considered patient-critical for expedite decisions.
CRITICAL_CATEGORIES: frozenset[str] = frozenset({"pharmaceutical", "cold_chain"})

AGENT_RESOLUTION = "resolution"
AGENT_REORDER = "reorder"
AGENT_RETURNS = "returns"
AGENTS = (AGENT_RESOLUTION, AGENT_REORDER, AGENT_RETURNS)
