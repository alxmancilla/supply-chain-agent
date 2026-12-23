"""Offline stand-ins: lexical search instead of Atlas Vector Search, and a scripted chat model."""

import json
import re
from collections.abc import Callable
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage

from supply_chain_agent.core.retrieval import SearchResult

_TOKEN = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> set[str]:
    return {t for t in _TOKEN.findall(text.lower()) if len(t) > 2}


def _matches(doc: dict[str, Any], filter_: dict[str, Any]) -> bool:
    for key, cond in filter_.items():
        value = doc.get(key)
        if isinstance(cond, dict) and "$in" in cond:
            if value not in cond["$in"]:
                return False
        elif value != cond:
            return False
    return True


def lexical_search(collection: Any, spec: Any, query: str, settings: Any, filter_: dict[str, Any],
                   limit: int = 5) -> SearchResult:
    q = _tokens(query)
    hits = []
    for doc in collection.find({}):
        if not _matches(doc, filter_):
            continue
        text = str(doc.get(spec.path, ""))
        d = _tokens(text)
        if not q or not d:
            continue
        score = len(q & d) / len(q | d) ** 0.5 / len(q) ** 0.5 if q & d else 0.0
        if text.strip().lower() == query.strip().lower():
            score = 1.0
        if score > 0:
            hit = {k: v for k, v in doc.items() if k != "_id"}
            hit["_score"] = round(score, 4)
            hits.append(hit)
    hits.sort(key=lambda h: -h["_score"])
    return SearchResult(hits[:limit], "lexical-fake")


Responder = Callable[[str, str], str | dict]


class ScriptedChat:
    """Chat model double. ``responder(system, user)`` returns text or a dict (serialized as JSON)."""

    def __init__(self, responder: Responder):
        self.responder = responder
        self.calls: list[tuple[str, str]] = []

    def invoke(self, messages: list[BaseMessage]) -> AIMessage:
        system = str(messages[0].content)
        user = "\n".join(str(m.content) for m in messages[1:])
        self.calls.append((system, user))
        out = self.responder(system, user)
        msg = AIMessage(json.dumps(out) if isinstance(out, dict) else out)
        msg.usage_metadata = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
        return msg
