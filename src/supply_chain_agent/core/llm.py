"""Chat model access shared by every agent.

* OpenAI-compatible endpoints (including API-gateway header auth and the Responses API).
* Optional fallback model via ``Runnable.with_fallbacks``.
* Structured output by JSON extraction + Pydantic validation with self-correcting retries.
  Gateways do not all support ``with_structured_output``; this works with any text model.
* A circuit breaker persisted in MongoDB so every worker process sees the same state.
"""

import json
import re
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, TypeVar

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.runnables import Runnable
from pydantic import BaseModel, SecretStr, ValidationError
from pymongo.database import Database

from supply_chain_agent.core.db import C
from supply_chain_agent.core.settings import Settings
from supply_chain_agent.core.time import utcnow

M = TypeVar("M", bound=BaseModel)

_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)


class StructuredOutputError(ValueError):
    pass


class CircuitOpenError(RuntimeError):
    pass


@dataclass
class LLMResult:
    value: Any
    usage: dict[str, int] = field(default_factory=dict)


def _chat_openai(api_key: SecretStr, model: str, base_url: str | None, header: str | None,
                 responses_api: bool, timeout: float) -> BaseChatModel:
    from langchain_openai import ChatOpenAI

    kwargs: dict[str, Any] = {
        "model": model,
        "base_url": base_url,
        "use_responses_api": responses_api,
        "temperature": 0,
        "timeout": timeout,
        "max_retries": 2,
    }
    if header:
        kwargs["api_key"] = "header-auth"
        kwargs["default_headers"] = {header: api_key.get_secret_value()}
    else:
        kwargs["api_key"] = api_key.get_secret_value()
    return ChatOpenAI(**{k: v for k, v in kwargs.items() if v is not None})


def build_chat_model(settings: Settings) -> Runnable:
    key = settings.effective_llm_api_key
    if key is None:
        raise ValueError("LLM_API_KEY is required")
    primary = _chat_openai(
        key,
        settings.effective_llm_model,
        settings.effective_llm_base_url,
        settings.effective_llm_api_key_header,
        settings.effective_llm_use_responses_api,
        settings.llm_timeout_seconds,
    )
    if not settings.fallback_configured:
        return primary
    fallback = _chat_openai(
        settings.llm_fallback_api_key,  # type: ignore[arg-type]
        settings.llm_fallback_model,  # type: ignore[arg-type]
        settings.llm_fallback_base_url,
        settings.llm_fallback_api_key_header,
        False,
        settings.llm_timeout_seconds,
    )
    return primary.with_fallbacks([fallback])


class CircuitBreaker:
    def __init__(self, db: Database | None, realm_id: str, threshold: int, cooldown_seconds: int):
        self._db = db
        self._id = f"llm_circuit:{realm_id}"
        self._threshold = threshold
        self._cooldown = cooldown_seconds

    def check(self) -> None:
        if self._db is None:
            return
        doc = self._db[C.AGENT_STATE].find_one({"_id": self._id}) or {}
        opened_until = doc.get("opened_until")
        if opened_until and opened_until > utcnow():
            raise CircuitOpenError(f"LLM circuit open until {opened_until.isoformat()}")

    def record_success(self) -> None:
        if self._db is not None:
            self._db[C.AGENT_STATE].update_one(
                {"_id": self._id, "failures": {"$ne": 0}},
                {"$set": {"failures": 0, "opened_until": None}},
            )

    def record_failure(self) -> None:
        if self._db is None:
            return
        doc = self._db[C.AGENT_STATE].find_one_and_update(
            {"_id": self._id}, {"$inc": {"failures": 1}}, upsert=True, return_document=True
        ) or {}
        if doc.get("failures", 0) >= self._threshold:
            self._db[C.AGENT_STATE].update_one(
                {"_id": self._id},
                {"$set": {"opened_until": utcnow() + timedelta(seconds=self._cooldown), "failures": 0}},
            )

    def reset(self) -> None:
        if self._db is not None:
            self._db[C.AGENT_STATE].update_one(
                {"_id": self._id}, {"$set": {"failures": 0, "opened_until": None}}, upsert=True
            )

    def status(self) -> dict[str, Any]:
        if self._db is None:
            return {"open": False}
        doc = self._db[C.AGENT_STATE].find_one({"_id": self._id}) or {}
        opened_until = doc.get("opened_until")
        return {
            "open": bool(opened_until and opened_until > utcnow()),
            "failures": doc.get("failures", 0),
            "opened_until": opened_until,
        }


def usage_from(message: Any) -> dict[str, int]:
    meta = getattr(message, "usage_metadata", None) or {}
    return {
        "input_tokens": int(meta.get("input_tokens", 0) or 0),
        "output_tokens": int(meta.get("output_tokens", 0) or 0),
        "calls": 1,
    }


def merge_usage(left: dict[str, int] | None, right: dict[str, int] | None) -> dict[str, int]:
    out = dict(left or {})
    for key, value in (right or {}).items():
        out[key] = out.get(key, 0) + value
    return out


def message_text(message: Any) -> str:
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(p for p in parts if p)
    return str(content or "")


def parse_json_object(text: str) -> dict[str, Any]:
    match = _JSON_BLOCK.search(text)
    if not match:
        raise ValueError("no JSON object found in model output")
    return json.loads(match.group(0))


class LLM:
    """Thin wrapper over a chat model adding the circuit breaker, usage and structured output."""

    def __init__(self, model: Runnable, breaker: CircuitBreaker | None = None, structured_attempts: int = 3):
        self.model = model
        self.breaker = breaker
        self.structured_attempts = structured_attempts

    def _invoke(self, messages: list[BaseMessage]) -> AIMessage:
        if self.breaker:
            self.breaker.check()
        try:
            result = self.model.invoke(messages)
        except Exception:
            if self.breaker:
                self.breaker.record_failure()
            raise
        if self.breaker:
            self.breaker.record_success()
        return result

    def text(self, system: str, user: str) -> LLMResult:
        result = self._invoke([SystemMessage(system), HumanMessage(user)])
        return LLMResult(message_text(result), usage_from(result))

    def structured(self, system: str, user: str, schema: type[M]) -> LLMResult:
        schema_hint = json.dumps(schema.model_json_schema(), separators=(",", ":"))
        messages: list[BaseMessage] = [
            SystemMessage(f"{system}\n\nRespond with ONE JSON object only, matching this JSON schema:\n{schema_hint}"),
            HumanMessage(user),
        ]
        usage: dict[str, int] = {}
        last_error = ""
        for _attempt in range(max(self.structured_attempts, 1)):
            result = self._invoke(messages)
            usage = merge_usage(usage, usage_from(result))
            raw = message_text(result)
            try:
                return LLMResult(schema.model_validate(parse_json_object(raw)), usage)
            except (ValueError, ValidationError) as exc:
                last_error = str(exc)[:800]
                messages = [
                    *messages,
                    AIMessage(raw),
                    HumanMessage(f"That output was invalid: {last_error}\nReturn only the corrected JSON object."),
                ]
        raise StructuredOutputError(f"{schema.__name__}: {last_error}")
