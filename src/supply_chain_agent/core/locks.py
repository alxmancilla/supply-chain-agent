"""Distributed lock: unique index on ``key`` + TTL on ``expires_at``.

Insert wins the lock; a duplicate-key error means someone else holds it. Expired locks are
taken over atomically (``delete_one`` guarded by ``expires_at``) instead of waiting for the TTL
monitor, which only runs every ~60 s.
"""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from uuid import uuid4

from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from supply_chain_agent.core.db import C
from supply_chain_agent.core.time import utcnow


class LockNotAcquired(RuntimeError):
    pass


class ResourceLock:
    def __init__(self, db: Database, realm_id: str, ttl_seconds: int = 300):
        self.coll = db[C.LOCKS]
        self.realm_id = realm_id
        self.ttl = ttl_seconds

    def _key(self, resource: str) -> str:
        return f"{self.realm_id}:{resource}"

    def try_acquire(self, resource: str, holder: str) -> bool:
        key = self._key(resource)
        now = utcnow()
        doc = {"key": key, "held_by": holder, "acquired_at": now, "expires_at": now + timedelta(seconds=self.ttl)}
        try:
            self.coll.insert_one(doc)
            return True
        except DuplicateKeyError:
            if self.coll.delete_one({"key": key, "expires_at": {"$lte": now}}).deleted_count:
                try:
                    self.coll.insert_one(doc)
                    return True
                except DuplicateKeyError:
                    return False
            return False

    def release(self, resource: str, holder: str) -> bool:
        return self.coll.delete_one({"key": self._key(resource), "held_by": holder}).deleted_count == 1

    @contextmanager
    def hold(self, resource: str, *, holder: str | None = None, attempts: int = 6,
             base_delay: float = 0.5) -> Iterator[str]:
        holder = holder or f"worker-{uuid4().hex[:8]}"
        for attempt in range(attempts):
            if self.try_acquire(resource, holder):
                break
            if attempt == attempts - 1:
                raise LockNotAcquired(resource)
            time.sleep(min(base_delay * (2**attempt), 16))
        try:
            yield holder
        finally:
            self.release(resource, holder)
