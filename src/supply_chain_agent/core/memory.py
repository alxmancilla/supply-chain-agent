"""Long- and short-term agent memory in one collection with one autoEmbed vector index.

kinds:
* ``semantic``   durable facts/preferences, deduplicated by vector similarity (``seen_count`` bump).
* ``episodic``   what happened in a past decision; always appended.
* ``short_term`` recent decisions with ``expires_at`` (TTL index), read by recency not similarity.

Embeddings are produced by Atlas (``autoEmbed``) — dedup compares the new text against stored
documents using the ``$vectorSearch`` score, so no vectors ever leave the database.
"""

import hashlib
from collections.abc import Callable
from datetime import timedelta
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel
from pymongo.database import Database
from pymongo.errors import PyMongoError

from supply_chain_agent.core import retrieval
from supply_chain_agent.core.db import C
from supply_chain_agent.core.settings import Settings
from supply_chain_agent.core.time import utcnow

MemoryKind = Literal["semantic", "episodic", "short_term"]

MEMORY_INDEX = "memories_autoembed"
MEMORY_SPEC = retrieval.SearchSpec(
    vector_index=MEMORY_INDEX,
    path="content",
    project=("memory_id", "kind", "agent_id", "metadata", "seen_count", "created_at"),
)

Searcher = Callable[..., retrieval.SearchResult]


class CanonicalFact(BaseModel):
    content: str


class MemoryStore:
    def __init__(self, db: Database, settings: Settings, searcher: Searcher = retrieval.search):
        self.db = db
        self.coll = db[C.MEMORIES]
        self.settings = settings
        self._search = searcher

    def _scope(self, agent_id: str, kind: MemoryKind, user_id: str | None) -> dict[str, Any]:
        scope: dict[str, Any] = {
            "realm_id": self.settings.realm_id,
            "agent_id": agent_id,
            "kind": kind,
            "tombstoned": False,
        }
        if user_id:
            scope["user_id"] = user_id
        return scope

    def recall(self, agent_id: str, kind: MemoryKind, query: str, limit: int = 3,
               user_id: str | None = None) -> list[dict[str, Any]]:
        result = self._search(self.coll, MEMORY_SPEC, query, self.settings, self._scope(agent_id, kind, user_id), limit)
        return result.hits

    def remember(self, agent_id: str, kind: MemoryKind, content: str, *, user_id: str | None = None,
                 metadata: dict[str, Any] | None = None, dedup: bool = True,
                 key: str | None = None) -> dict[str, Any]:
        """Store a memory. With ``key`` (e.g. the approval id), a retry stores it at most once."""
        content = content.strip()
        if not content:
            raise ValueError("memory content is empty")
        now = utcnow()
        if kind == "semantic" and dedup:
            # Exact match first: autoEmbed indexes new documents after a short delay (~20 s on Atlas),
            # so a repeat written right away would not be found by vector search yet.
            exact = self.coll.find_one({**self._scope(agent_id, kind, user_id), "content": content},
                                       {"memory_id": 1})
            similar = [exact] if exact else self.recall(agent_id, kind, content, limit=1, user_id=user_id)
            if similar and (exact or similar[0].get("_score", 0) >= self.settings.memory_dedup_score):
                memory_id = similar[0]["memory_id"]
                self.coll.update_one(
                    {"realm_id": self.settings.realm_id, "memory_id": memory_id},
                    {"$inc": {"seen_count": 1}, "$set": {"last_seen_at": now}},
                )
                return {"memory_id": memory_id, "status": "deduplicated"}
        memory_id = f"mem-{uuid4().hex[:12]}"
        if key:
            digest = hashlib.sha1(f"{self.settings.realm_id}|{agent_id}|{kind}|{key}".encode()).hexdigest()
            memory_id = f"mem-{digest[:12]}"
        doc: dict[str, Any] = {
            "memory_id": memory_id,
            "realm_id": self.settings.realm_id,
            "agent_id": agent_id,
            "user_id": user_id,
            "kind": kind,
            "content": content,
            "metadata": metadata or {},
            "seen_count": 1,
            "tombstoned": False,
            "created_at": now,
        }
        if kind == "short_term":
            doc["expires_at"] = now + timedelta(seconds=self.settings.short_term_memory_ttl_seconds)
        if key:
            result = self.coll.update_one({"realm_id": self.settings.realm_id, "memory_id": memory_id},
                                          {"$setOnInsert": doc}, upsert=True)
            return {"memory_id": memory_id, "status": "stored" if result.upserted_id is not None else "exists"}
        self.coll.insert_one(doc)
        return {"memory_id": doc["memory_id"], "status": "stored"}

    def remember_safely(self, agent_id: str, kind: MemoryKind, content: str, **kwargs: Any) -> dict[str, Any]:
        """Never fail the business transaction because a memory write failed: queue it for retry."""
        try:
            return self.remember(agent_id, kind, content, **kwargs)
        except (PyMongoError, OSError) as exc:
            self.db[C.DEAD_LETTERS].insert_one({
                "realm_id": self.settings.realm_id,
                "type": "memory_write",
                "payload": {"agent_id": agent_id, "kind": kind, "content": content, **kwargs},
                "error": exc.__class__.__name__,
                "attempts": 0,
                "resolved": False,
                "created_at": utcnow(),
            })
            return {"status": "queued_for_retry"}

    def retry_failed_writes(self, max_attempts: int = 3, limit: int = 50) -> dict[str, int]:
        stats = {"retried": 0, "resolved": 0, "failed": 0}
        query = {"realm_id": self.settings.realm_id, "type": "memory_write", "resolved": False,
                 "attempts": {"$lt": max_attempts}}
        for item in self.db[C.DEAD_LETTERS].find(query).limit(limit):
            stats["retried"] += 1
            payload = dict(item["payload"])
            try:
                self.remember(payload.pop("agent_id"), payload.pop("kind"), payload.pop("content"), **payload)
                self.db[C.DEAD_LETTERS].update_one({"_id": item["_id"]}, {"$set": {"resolved": True}})
                stats["resolved"] += 1
            except (PyMongoError, OSError, ValueError):
                self.db[C.DEAD_LETTERS].update_one({"_id": item["_id"]}, {"$inc": {"attempts": 1}})
                stats["failed"] += 1
        return stats

    def recent_short_term(self, agent_id: str, match: dict[str, Any], limit: int = 5) -> list[dict[str, Any]]:
        query = {
            "realm_id": self.settings.realm_id,
            "agent_id": agent_id,
            "kind": "short_term",
            "expires_at": {"$gt": utcnow()},
            **{f"metadata.{k}": v for k, v in match.items()},
        }
        return list(self.coll.find(query, {"_id": 0}).sort("created_at", -1).limit(limit))

    def list_memories(self, agent_id: str | None = None, kind: MemoryKind | None = None,
                      limit: int = 100) -> list[dict]:
        query: dict[str, Any] = {"realm_id": self.settings.realm_id, "tombstoned": False}
        if agent_id:
            query["agent_id"] = agent_id
        if kind:
            query["kind"] = kind
        return list(self.coll.find(query, {"_id": 0}).sort("created_at", -1).limit(limit))

    def tombstone(self, memory_ids: list[str], replaced_by: str | None = None) -> int:
        result = self.coll.update_many(
            {"realm_id": self.settings.realm_id, "memory_id": {"$in": memory_ids}},
            {"$set": {"tombstoned": True, "replaced_by": replaced_by, "tombstoned_at": utcnow()}},
        )
        return result.modified_count

    def consolidate(self, agent_id: str, llm: Any, *, threshold: float = 0.85, dry_run: bool = False,
                    limit: int = 200) -> list[dict[str, Any]]:
        """Cluster near-duplicate semantic memories and replace each cluster with one canonical fact."""
        memories = self.list_memories(agent_id, "semantic", limit)
        clustered: set[str] = set()
        clusters: list[list[dict[str, Any]]] = []
        for memory in memories:
            if memory["memory_id"] in clustered:
                continue
            neighbours = self.recall(agent_id, "semantic", memory["content"], limit=10, user_id=memory.get("user_id"))
            cluster = [memory] + [
                n for n in neighbours
                if n["memory_id"] != memory["memory_id"]
                and n["memory_id"] not in clustered
                and n.get("_score", 0) >= threshold
            ]
            if len(cluster) > 1:
                clustered.update(m["memory_id"] for m in cluster)
                clusters.append(cluster)
        report = []
        for cluster in clusters:
            facts = "\n".join(f"- {m['content']}" for m in cluster)
            canonical = llm.structured(
                "Merge these near-duplicate operational memories into one precise canonical fact. "
                "Keep every concrete value (IDs, thresholds, preferences). Do not invent details.",
                facts,
                CanonicalFact,
            ).value.content
            entry = {"canonical": canonical, "merged": [m["memory_id"] for m in cluster]}
            if not dry_run:
                stored = self.remember(agent_id, "semantic", canonical, user_id=cluster[0].get("user_id"),
                                       metadata={"canonical": True, "consolidated_from": entry["merged"]},
                                       dedup=False)
                self.tombstone(entry["merged"], replaced_by=stored["memory_id"])
                entry["memory_id"] = stored["memory_id"]
            report.append(entry)
        return report
