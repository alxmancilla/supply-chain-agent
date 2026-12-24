"""Context engineering: token budgets for prompt sections and a manifest of what the model saw."""

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any


@lru_cache(maxsize=1)
def _encoder() -> Any:
    try:
        import tiktoken

        return tiktoken.get_encoding("cl100k_base")
    except Exception:  # tiktoken is optional (extra "tokens")
        return None


def count_tokens(text: str) -> int:
    enc = _encoder()
    if enc is not None:
        return len(enc.encode(text))
    return int(len(text.split()) * 1.3) + 1


@dataclass
class Section:
    name: str
    lines: list[str]
    priority: int  # lower = trimmed first


@dataclass
class BudgetReport:
    budget: int
    used: int = 0
    sections: dict[str, dict[str, int]] = field(default_factory=dict)

    @property
    def trimmed(self) -> bool:
        return any(s["dropped"] for s in self.sections.values())

    def as_dict(self) -> dict[str, Any]:
        return {"budget": self.budget, "used": self.used, "trimmed": self.trimmed, "sections": self.sections}


def fit_sections(sections: list[Section], budget: int) -> tuple[dict[str, str], BudgetReport]:
    """Drop lines from the end of the lowest-priority sections until the total fits the budget."""
    kept = {s.name: list(s.lines) for s in sections}
    tokens = {s.name: [count_tokens(line) for line in s.lines] for s in sections}
    total = sum(sum(t) for t in tokens.values())
    for section in sorted(sections, key=lambda s: s.priority):
        while total > budget and kept[section.name]:
            kept[section.name].pop()
            total -= tokens[section.name].pop()
    report = BudgetReport(budget=budget, used=total)
    for s in sections:
        report.sections[s.name] = {"kept": len(kept[s.name]), "dropped": len(s.lines) - len(kept[s.name])}
    return {name: "\n".join(lines) for name, lines in kept.items()}, report


def build_manifest(*, sources: list[dict[str, Any]], budget: BudgetReport | None = None,
                   guardrails: list[str] | None = None, degraded: list[str] | None = None,
                   **extra: Any) -> dict[str, Any]:
    """A reviewable record of the context behind a decision, stored with the decision."""
    return {
        "sources": [s for s in sources if s.get("count", 0) or s.get("always")],
        "budget": budget.as_dict() if budget else None,
        "guardrails": guardrails or [],
        "degraded": degraded or [],
        **extra,
    }
