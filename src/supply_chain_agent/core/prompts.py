"""Prompt harness: each agent keeps reviewable prompts in ``agents/<agent>/prompts/*.md``.

``system.md`` + ``guardrails.md`` form the system prompt. A missing guardrails file fails closed.
Prompts are filled with :func:`render`, which substitutes ``{{name}}`` placeholders only, so braces
in markdown (JSON examples) never break formatting.
"""

import re
from functools import lru_cache
from pathlib import Path

AGENTS_DIR = Path(__file__).resolve().parent.parent / "agents"
ALLOWED_AGENTS = frozenset({"resolution", "reorder", "returns"})
_NAME = re.compile(r"^[a-z_]+$")
_PLACEHOLDER = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")


@lru_cache
def load_prompt(agent: str, name: str) -> str:
    if agent not in ALLOWED_AGENTS or not _NAME.match(name):
        raise ValueError(f"unknown prompt {agent}/{name}")
    path = AGENTS_DIR / agent / "prompts" / f"{name}.md"
    return path.read_text(encoding="utf-8").strip()


@lru_cache
def system_prompt(agent: str) -> str:
    return f"{load_prompt(agent, 'system')}\n\n---\n\n{load_prompt(agent, 'guardrails')}"


def render(template: str, **values: object) -> str:
    return _PLACEHOLDER.sub(lambda m: str(values.get(m.group(1), m.group(0))), template)


def untrusted(label: str, text: str) -> str:
    """Wrap untrusted text (customer input, retrieved records) in delimiters the guardrails reference."""
    cleaned = text.replace("\x00", "").replace(f"</{label}>", "")
    return f"<{label}>\n{cleaned}\n</{label}>"
