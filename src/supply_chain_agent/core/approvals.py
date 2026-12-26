"""One approvals inbox for every agent.

Lifecycle: ``pending → approved | rejected | expired``; ``approved → executed | failed``.

Graph nodes call :meth:`ApprovalStore.request` (idempotent upsert — LangGraph re-runs the node
from the top on resume) and then ``interrupt(request.model_dump())``. After resume, the node records
the decision. Approvals without a graph thread (rule proposals from batch jobs) are decided
directly by the service layer.

Approvals that wait on a graph thread get ``expires_at``: the thread's saved progress is deleted
after ``checkpoint_ttl_seconds``, so the approval must expire before that.
"""

import hashlib
import json
from datetime import timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field
from pymongo import ReturnDocument
from pymongo.database import Database

from supply_chain_agent.core.db import C
from supply_chain_agent.core.settings import Settings
from supply_chain_agent.core.time import event, utcnow

ApprovalKind = Literal["purchase_order", "expedite", "carrier_switch", "reallocation", "procedure", "return_escalation"]
ApprovalStatus = Literal["pending", "approved", "rejected", "executed", "expired", "failed"]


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
        now = utcnow()
        expiry = {"expires_at": now + timedelta(seconds=self.settings.approval_ttl_seconds)} if req.thread_id else {}
        self.coll.update_one(
            self._q(req.approval_id),
            {"$setOnInsert": {
                **doc,
                **expiry,
                "realm_id": self.settings.realm_id,
                "status": "pending",
                "requested_at": now,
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

    def decide_once(self, approval_id: str, decision: ApprovalDecision) -> dict[str, Any] | None:
        """Record a decision if the approval is still pending. ``None`` if it was already decided."""
        status = "approved" if decision.approved else "rejected"
        return self._update_if(approval_id, "pending", {
            "$set": {"status": status, "decided_by": decision.decided_by, "note": decision.note,
                     "decided_at": utcnow()},
            "$push": {"events": event(status, decision.decided_by, decision.note)},
        })

    def _update_if(self, approval_id: str, expected: str, update: dict[str, Any]) -> dict[str, Any] | None:
        """Apply ``update`` only from status ``expected``; the updated document, or ``None`` if it did not match."""
        before = self.coll.find_one_and_update(
            {**self._q(approval_id), "status": expected}, update,
            projection={"_id": 1}, return_document=ReturnDocument.BEFORE,
        )
        # BEFORE + re-read: the filter references the field being changed (mongomock re-applies it for AFTER).
        return None if before is None else self.get(approval_id)

    def record_decision(self, approval_id: str, decision: ApprovalDecision) -> dict[str, Any] | None:
        """Record a decision once. Later calls return the stored document unchanged.

        Callers must act on the returned document, not on ``decision``: a second request may lose.
        """
        return self.decide_once(approval_id, decision) or self.get(approval_id)

    def _close(self, approval_id: str, expected: str, status: str, by: str, note: str,
               fields: dict[str, Any]) -> dict[str, Any] | None:
        return self._update_if(approval_id, expected,
                               {"$set": {"status": status, **fields}, "$push": {"events": event(status, by, note)}})

    def mark_executed(self, approval_id: str, result: dict[str, Any] | None = None) -> None:
        self._close(approval_id, "approved", "executed", "system", "",
                    {"result": result or {}, "executed_at": utcnow()})

    def mark_failed(self, approval_id: str, reason: str, result: dict[str, Any] | None = None) -> dict | None:
        """An approved action could not be carried out because the facts changed while it waited."""
        return self._close(approval_id, "approved", "failed", "system", reason,
                           {"result": {"reason": reason, **(result or {})}, "failed_at": utcnow()})

    def expire(self, approval_id: str, reason: str) -> dict[str, Any] | None:
        """Close a pending approval nobody decided in time. ``None`` if it was decided meanwhile."""
        return self._close(approval_id, "pending", "expired", "system", reason, {"expired_at": utcnow()})

    def overdue(self, limit: int = 100) -> list[dict[str, Any]]:
        query = {"realm_id": self.settings.realm_id, "status": "pending", "expires_at": {"$lt": utcnow()}}
        return list(self.coll.find(query, {"_id": 0}).limit(limit))

    def unfinished(self, older_than: timedelta, limit: int = 50) -> list[dict[str, Any]]:
        """Decided approvals whose agent thread was not confirmed finished (e.g. a crash after the decision)."""
        query = {"realm_id": self.settings.realm_id, "status": {"$in": ["approved", "rejected"]},
                 "thread_id": {"$type": "string"}, "thread_closed": {"$ne": True},
                 "decided_at": {"$lt": utcnow() - older_than}}
        return list(self.coll.find(query, {"_id": 0}).sort("decided_at", 1).limit(limit))

    def close_thread(self, approval_id: str) -> None:
        self.coll.update_one(self._q(approval_id), {"$set": {"thread_closed": True}})

    def auto_approve(self, req: ApprovalRequest, reason: str) -> dict[str, Any] | None:
        self.request(req)
        return self.record_decision(req.approval_id, ApprovalDecision(approved=True, decided_by="policy", note=reason))
