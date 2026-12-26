"""Procedural memory: one governed rule lifecycle shared by all agents.

``proposed`` (user, extractor or evaluation) → human approval → ``active`` → weight adjusted by
outcomes. Only active rules are ever injected into prompts, so text derived from untrusted input
cannot reach a system prompt without a human reviewing it first.
"""

import hashlib
import re
from collections.abc import Callable
from typing import Any, Literal

from pymongo.database import Database

from supply_chain_agent.core import retrieval
from supply_chain_agent.core.approvals import ApprovalRequest, ApprovalStore
from supply_chain_agent.core.db import C
from supply_chain_agent.core.settings import Settings
from supply_chain_agent.core.time import utcnow

RuleSource = Literal["user", "extractor", "evaluation", "seed"]

PROCEDURE_INDEX = "procedures_autoembed"
PROCEDURE_SPEC = retrieval.SearchSpec(
    vector_index=PROCEDURE_INDEX,
    path="text",
    project=("rule_id", "agent_id", "category", "pattern", "rule", "weight", "status"),
)

GLOBAL_AGENT = "*"
REWARD_KEYS_KEPT = 200


def rule_id_for(agent_id: str, rule: str) -> str:
    normalized = re.sub(r"\s+", " ", rule.strip().lower())
    return "rule-" + hashlib.sha1(f"{agent_id}|{normalized}".encode()).hexdigest()[:12]


def rank_score(hit: dict[str, Any]) -> float:
    """Relevance boosted by learned weight: weight 0 → ×1.0, +10 → ×2.0, −5 → ×0.5."""
    weight = max(-5.0, min(float(hit.get("weight", 0) or 0), 10.0))
    return float(hit.get("_score", 0) or 0) * (1 + 0.1 * weight)


class ProcedureStore:
    def __init__(self, db: Database, settings: Settings, approvals: ApprovalStore,
                 searcher: Callable[..., retrieval.SearchResult] = retrieval.search):
        self.coll = db[C.PROCEDURES]
        self.settings = settings
        self.approvals = approvals
        self._search = searcher

    def _q(self, rule_id: str) -> dict[str, Any]:
        return {"realm_id": self.settings.realm_id, "rule_id": rule_id}

    def retrieve(self, agent_id: str, query: str, limit: int = 3, category: str | None = None) -> list[dict]:
        filter_: dict[str, Any] = {
            "realm_id": self.settings.realm_id,
            "status": "active",
            "agent_id": {"$in": [agent_id, GLOBAL_AGENT]},
        }
        if category:
            filter_["category"] = category
        hits = self._search(self.coll, PROCEDURE_SPEC, query, self.settings, filter_, limit * 3).hits
        return sorted(hits, key=rank_score, reverse=True)[:limit]

    def list_rules(self, agent_id: str | None = None, status: str | None = "active", limit: int = 100) -> list[dict]:
        query: dict[str, Any] = {"realm_id": self.settings.realm_id}
        if agent_id:
            query["agent_id"] = {"$in": [agent_id, GLOBAL_AGENT]}
        if status:
            query["status"] = status
        return list(self.coll.find(query, {"_id": 0}).sort([("weight", -1), ("created_at", -1)]).limit(limit))

    def get(self, rule_id: str) -> dict[str, Any] | None:
        return self.coll.find_one(self._q(rule_id), {"_id": 0})

    def propose(self, agent_id: str, rule: str, *, pattern: str = "", category: str = "general",
                source: RuleSource = "user", evidence: dict[str, Any] | None = None,
                request_approval: bool = True, dedup: bool = True) -> dict[str, Any]:
        """Stage a rule. Near-duplicates of existing proposed/active rules only add evidence."""
        rule = rule.strip()
        if not rule:
            raise ValueError("rule text is empty")
        text = f"{pattern.strip()}\n{rule}".strip()
        if dedup:
            existing = self._search(
                self.coll, PROCEDURE_SPEC, text, self.settings,
                {"realm_id": self.settings.realm_id, "agent_id": agent_id,
                 "status": {"$in": ["proposed", "active"]}},
                1,
            ).hits
            if existing and existing[0].get("_score", 0) >= self.settings.rule_dedup_score:
                rid = existing[0]["rule_id"]
                self.coll.update_one(self._q(rid), {"$inc": {"evidence_count": 1}, "$set": {"updated_at": utcnow()}})
                return {**(self.get(rid) or {}), "deduplicated": True}
        rid = rule_id_for(agent_id, rule)
        self.coll.update_one(
            self._q(rid),
            {
                "$setOnInsert": {
                    "realm_id": self.settings.realm_id,
                    "rule_id": rid,
                    "agent_id": agent_id,
                    "category": category,
                    "pattern": pattern.strip(),
                    "rule": rule,
                    "text": text,
                    "status": "proposed",
                    "weight": 0.0,
                    "applied_count": 0,
                    "source": source,
                    "created_at": utcnow(),
                },
                "$inc": {"evidence_count": 1},
                "$set": {"evidence": evidence or {}, "updated_at": utcnow()},
            },
            upsert=True,
        )
        doc = self.get(rid) or {}
        if request_approval and doc.get("status") == "proposed":
            approval = self.approvals.request(ApprovalRequest(
                approval_id=f"apr-{rid}",
                agent_id=agent_id,
                kind="procedure",
                title=f"Activate rule for {agent_id}: {rule[:80]}",
                summary=f"Pattern: {pattern or '—'}\nRule: {rule}\nSource: {source}",
                payload={"rule_id": rid},
            ))
            self.coll.update_one(self._q(rid), {"$set": {"approval_id": approval["approval_id"]}})
            doc["approval_id"] = approval["approval_id"]
        return doc

    def set_status(self, rule_id: str, status: Literal["active", "rejected", "retired"], by: str,
                   expected: tuple[str, ...] | None = None) -> dict | None:
        """Change a rule's status; with ``expected``, only from one of those statuses."""
        query = {**self._q(rule_id), **({"status": {"$in": list(expected)}} if expected else {})}
        self.coll.update_one(query, {"$set": {"status": status, "status_by": by, "updated_at": utcnow()}})
        return self.get(rule_id)

    def reward(self, rule_ids: list[str], delta: float, key: str | None = None) -> int:
        """Adjust rule weights. With ``key`` (e.g. the approval id), a retry never applies the same reward twice."""
        if not rule_ids:
            return 0
        query: dict[str, Any] = {"realm_id": self.settings.realm_id, "rule_id": {"$in": rule_ids}}
        update: dict[str, Any] = {"$inc": {"weight": delta, "applied_count": 1}, "$set": {"updated_at": utcnow()}}
        if key:
            query["reward_keys"] = {"$ne": key}
            update["$push"] = {"reward_keys": {"$each": [key], "$slice": -REWARD_KEYS_KEPT}}
        result = self.coll.update_many(query, update)
        return result.modified_count


def format_rules(rules: list[dict[str, Any]]) -> str:
    if not rules:
        return ""
    # The pattern says WHEN a rule applies. Without it the model treats conditional rules as unconditional.
    lines = []
    for r in rules:
        head = f"- [{r['rule_id']}] ({r.get('category', 'general')}, weight {float(r.get('weight', 0) or 0):+.1f})"
        pattern = (r.get("pattern") or "").strip()
        lines.append(f"{head} ONLY WHEN: {pattern} → {r['rule']}" if pattern else f"{head} {r['rule']}")
    return "\n".join(lines)
