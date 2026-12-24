"""Helpers shared by every LangGraph agent: per-turn reset reducers, timing and failure isolation."""

import functools
import time
from collections.abc import Callable
from typing import Any

import structlog
from langgraph.errors import GraphBubbleUp

from supply_chain_agent.core.llm import merge_usage

log = structlog.get_logger()

RESET = "__reset__"


def extend_list(left: list | None, right: list | str | None) -> list:
    if right == RESET:
        return []
    return [*(left or []), *(right or [])]


def merge_dict(left: dict | None, right: dict | str | None) -> dict:
    if right == RESET:
        return {}
    return {**(left or {}), **(right or {})}


def add_usage(left: dict | None, right: dict | str | None) -> dict:
    if right == RESET:
        return {}
    return merge_usage(left, right)  # type: ignore[arg-type]


def turn_reset() -> dict[str, str]:
    """Input fragment that clears accumulated per-turn channels when a new turn starts on a thread."""
    return {"degraded": RESET, "latency_ms": RESET, "usage": RESET}


def node(name: str, *, isolate: bool = False) -> Callable:
    """Time a node into ``latency_ms``; with ``isolate=True`` failures become a ``degraded`` marker.

    Interrupts (``GraphBubbleUp``) always propagate so human-in-the-loop pauses still work.
    """

    def decorator(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
        @functools.wraps(fn)
        def wrapper(state: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            start = time.perf_counter()
            try:
                update = fn(state, *args, **kwargs) or {}
            except GraphBubbleUp:
                raise
            except Exception as exc:
                if not isolate:
                    raise
                log.warning("node_failed", node=name, error=exc.__class__.__name__)
                update = {"degraded": [f"{name}:{exc.__class__.__name__}"]}
            elapsed = round((time.perf_counter() - start) * 1000, 1)
            latency = dict(update.get("latency_ms") or {})
            latency[name] = elapsed
            return {**update, "latency_ms": latency}

        return wrapper

    return decorator


def interrupts_of(result: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for item in result.get("__interrupt__", []) or []:
        value = getattr(item, "value", None)
        if value is None and isinstance(item, dict):
            value = item.get("value")
        if isinstance(value, dict):
            out.append(value)
    return out
