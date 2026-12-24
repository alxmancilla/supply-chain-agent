"""Offline evals for the deterministic parts of every agent, gated against a committed baseline.

Suites (datasets in ``evals/datasets/*.jsonl``):
* ``resolution_routing`` — intent routing + entity extraction.
* ``reorder_guardrails`` — purchase-order guardrail verdicts.
* ``returns_disposition`` — deterministic disposition fast paths.

``supply-chain-agent evals`` exits 2 when any score drops more than the tolerance below baseline.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
DATASETS = HERE / "datasets"
BASELINE = HERE / "baseline.json"
TOLERANCE = 0.02


def load(name: str) -> list[dict[str, Any]]:
    path = DATASETS / f"{name}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def resolution_routing() -> dict[str, Any]:
    from supply_chain_agent.agents.resolution.intents import extract_entities, heuristic_intent

    cases = load("resolution_routing")
    failures = []
    for case in cases:
        intent = heuristic_intent(case["text"]) or "general"
        entities = extract_entities(case["text"])
        expected = case.get("entities", {})
        ok = intent == case["intent"] and all(entities.get(k) == v for k, v in expected.items())
        if not ok:
            failures.append({"text": case["text"], "intent": intent, "entities": entities})
    return {"score": 1 - len(failures) / len(cases), "n": len(cases), "failures": failures}


def reorder_guardrails() -> dict[str, Any]:
    from supply_chain_agent.evals.suites import reorder_guardrail_verdict

    cases = load("reorder_guardrails")
    failures = [c for c in cases if reorder_guardrail_verdict(c) != c["valid"]]
    return {"score": 1 - len(failures) / len(cases), "n": len(cases), "failures": failures}


def returns_disposition() -> dict[str, Any]:
    from supply_chain_agent.evals.suites import returns_fast_path

    cases = load("returns_disposition")
    failures = []
    for case in cases:
        got = returns_fast_path(case)
        if got != case["disposition"]:
            failures.append({**case, "got": got})
    return {"score": 1 - len(failures) / len(cases), "n": len(cases), "failures": failures}


SUITES: dict[str, Callable[[], dict[str, Any]]] = {
    "resolution_routing": resolution_routing,
    "reorder_guardrails": reorder_guardrails,
    "returns_disposition": returns_disposition,
}


def run_all() -> dict[str, dict[str, Any]]:
    return {name: suite() for name, suite in SUITES.items()}


def main(update_baseline: bool = False) -> int:
    results = run_all()
    scores = {name: round(r["score"], 4) for name, r in results.items()}
    for name, r in results.items():
        print(f"{name:24s} {r['score']:.3f}  (n={r['n']})")
        for failure in r["failures"][:5]:
            print(f"    ✗ {json.dumps(failure, default=str)[:300]}")
    if update_baseline:
        BASELINE.write_text(json.dumps(scores, indent=2) + "\n")
        print(f"baseline updated: {BASELINE}")
        return 0
    baseline = json.loads(BASELINE.read_text()) if BASELINE.exists() else {}
    regressions = {k: (baseline[k], v) for k, v in scores.items() if k in baseline and v < baseline[k] - TOLERANCE}
    for name, (old, new) in regressions.items():
        print(f"REGRESSION {name}: {old:.3f} → {new:.3f}")
    return 2 if regressions else 0
