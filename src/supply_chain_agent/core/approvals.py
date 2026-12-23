"""One approvals inbox for every agent.

Lifecycle: ``pending → approved | rejected → executed``.

Graph nodes call :meth:`ApprovalStore.request` (idempotent upsert — LangGraph re-runs the node
from the top on resume) and then ``interrupt(request.model_dump())``. After resume, the node records
the decision. Approvals without a graph thread (rule proposals from batch jobs) are decided
directly by the service layer.
"""

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, Field
from pymongo import ReturnDocument
from pymongo.database import Database

from supply_chain_agent.core.db import C
from supply_chain_agent.core.settings import Settings
from supply_chain_agent.core.time import event, utcnow

ApprovalKind = Literal["purchase_order", "expedite", "carrier_switch", "reallocation", "procedure", "return_escalation"]
ApprovalStatus = Literal["pending", "approved", "rejected", "executed"]


class ApprovalRequest(BaseModel):
    """The payload passed to ``interrupt()`` and stored in the approvals collection."""

    approval_id: str
    agent_id: str
    kind: ApprovalKind
    title: str
    summary: str = ""
    amount_usd: float | None = None
    thread_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class ApprovalDecision(BaseModel):
    """The value passed to ``Command(resume=...)``."""

    approved: bool
    decided_by: str = "human"
    note: str = ""


def approval_id_for(*parts: Any) -> str:
    digest = hashlib.sha1(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:12]
    return f"apr-{digest}"


class ApprovalStore:
    def __init__(self, db: Database, settings: Settings):
        self.coll = db[C.APPROVALS]
        self.settings = settings

    def _q(self, approval_id: str) -> dict[str, Any]:
        return {"realm_id": self.settings.realm_id, "approval_id": approval_id}

    def request(self, req: ApprovalRequest) -> dict[str, Any]:
        doc = req.model_dump()
        self.coll.update_one(
            self._q(req.approval_id),
            {"$setOnInsert": {
                **doc,
                "realm_id": self.settings.realm_id,
                "status": "pending",
                "requested_at": utcnow(),
                "events": [event("pending", req.agent_id, req.title)],
            }},
            upsert=True,
        )
        return self.get(req.approval_id) or doc

    def get(self, approval_id: str) -> dict[str, Any] | None:
        return self.coll.find_one(self._q(approval_id), {"_id": 0})

    def list_approvals(self, status: ApprovalStatus | None = None, agent_id: str | None = None,
                       limit: int = 100) -> list[dict]:
        query: dict[str, Any] = {"realm_id": self.settings.realm_id}
        if status:
            query["status"] = status
        if agent_id:
            query["agent_id"] = agent_id
        return list(self.coll.find(query, {"_id": 0}).sort("requested_at", -1).limit(limit))

    def record_decision(self, approval_id: str, decision: ApprovalDecision) -> dict[str, Any] | None:
        """Record a decision once. Later calls return the stored document unchanged."""
        status = "approved" if decision.approved else "rejected"
        updated = self.coll.find_one_and_update(
            {**self._q(approval_id), "status": "pending"},
            {
                "$set": {"status": status, "decided_by": decision.decided_by, "note": decision.note,
                         "decided_at": utcnow()},
                "$push": {"events": event(status, decision.decided_by, decision.note)},
            },
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )
        return updated or self.get(approval_id)

    def mark_executed(self, approval_id: str, result: dict[str, Any] | None = None) -> None:
        self.coll.update_one(
            {**self._q(approval_id), "status": "approved"},
            {"$set": {"status": "executed", "result": result or {}, "executed_at": utcnow()},
             "$push": {"events": event("executed", "system")}},
        )

    def auto_approve(self, req: ApprovalRequest, reason: str) -> dict[str, Any] | None:
        self.request(req)
        return self.record_decision(req.approval_id, ApprovalDecision(approved=True, decided_by="policy", note=reason))
