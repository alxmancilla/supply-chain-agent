"""Adapters from flat eval cases to the agents' deterministic functions."""

from typing import Any


def returns_fast_path(case: dict[str, Any]) -> str | None:
    from supply_chain_agent.agents.returns.graph import disposition_fast_path

    state = {
        "classification": {"category": case["category"]},
        "request": {"lot_id": case.get("lot_id", "")},
        "context": {
            "product": {"unit_cost": case.get("unit_cost")},
            "supplier": {"scorecard": {"defect_rate_pct": case.get("defect_rate_pct", 0)}},
            "supplier_quality": ([{"doc_id": "SUP-QA", "text": case["capa_text"]}] if case.get("capa_text") else []),
        },
    }
    result = disposition_fast_path(state)
    return result[1] if result else None


def reorder_guardrail_verdict(case: dict[str, Any]) -> bool:
    from supply_chain_agent.agents.reorder.graph import validate_recommendation

    return not validate_recommendation(case["recommendation"], case["context"])
