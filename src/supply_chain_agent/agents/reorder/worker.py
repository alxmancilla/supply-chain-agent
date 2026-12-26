"""Event-driven reorder worker: a change stream on ``reorder_alerts`` with a polling fallback.

* The resume token is persisted in ``agent_state`` so a restart continues where it stopped.
* After the stream opens, pending alerts are drained so nothing inserted while the worker was
  down is missed. Every alert goes through the atomic claim, so several workers can run at once.
* A stale/expired resume token (codes 260, 286) is cleared and the stream restarted.
* Deployments without change streams (standalone mongod, tests) fall back to polling.
* Maintenance also expires overdue approvals (for every agent) and finishes runs that crashed
  after a person decided.
"""

import threading
import time
from typing import Any
from uuid import uuid4

import structlog
from pymongo.errors import OperationFailure, PyMongoError

from supply_chain_agent import services
from supply_chain_agent.agents.reorder import service
from supply_chain_agent.core.db import C
from supply_chain_agent.core.runtime import Runtime
from supply_chain_agent.core.time import utcnow

log = structlog.get_logger()

STALE_TOKEN_CODES = {260, 286}  # InvalidResumeToken, ChangeStreamHistoryLost
UNSUPPORTED_CODES = {40573, 40324, 115}  # not a replica set, unrecognized stage, command not supported
MAINTENANCE_SECONDS = 60


class ChangeStreamsUnsupported(RuntimeError):
    pass


def _token_id(runtime: Runtime) -> str:
    return f"reorder_resume_token:{runtime.realm_id}"


def load_resume_token(runtime: Runtime) -> Any:
    doc = runtime.db[C.AGENT_STATE].find_one({"_id": _token_id(runtime)}) or {}
    return doc.get("token")


def save_resume_token(runtime: Runtime, token: Any) -> None:
    if token is not None:
        runtime.db[C.AGENT_STATE].update_one(
            {"_id": _token_id(runtime)}, {"$set": {"token": token, "updated_at": utcnow()}}, upsert=True)


def clear_resume_token(runtime: Runtime) -> None:
    runtime.db[C.AGENT_STATE].delete_one({"_id": _token_id(runtime)})


def change_pipeline(realm_id: str) -> list[dict[str, Any]]:
    return [{"$match": {
        "operationType": {"$in": ["insert", "update", "replace"]},
        "fullDocument.realm_id": realm_id,
        "fullDocument.status": "pending",
    }}]


def _process(runtime: Runtime, alert_id: str, worker_id: str) -> None:
    try:
        turn = service.process_alert(runtime, alert_id, worker_id)
        log.info("reorder_processed", alert_id=alert_id, status=turn.status, answer=turn.answer[:200])
    except Exception:  # never let one alert kill the worker
        log.exception("reorder_process_crashed", alert_id=alert_id)


def _drain(runtime: Runtime, worker_id: str) -> None:
    try:
        for turn in service.drain_pending(runtime, worker_id=worker_id):
            log.info("reorder_drained", thread_id=turn.thread_id, status=turn.status)
    except PyMongoError:
        log.exception("reorder_drain_failed")


def _maintenance(runtime: Runtime) -> None:
    try:
        service.recover_stale(runtime)
        stats = runtime.memory.retry_failed_writes()
        if stats["retried"]:
            log.info("memory_retry", **stats)
    except PyMongoError:
        log.exception("reorder_maintenance_failed")
    try:
        approvals = services.approval_maintenance(runtime)
        if any(approvals.values()):
            log.info("approval_maintenance", **approvals)
    except Exception:
        log.exception("approval_maintenance_failed")


def _watch(runtime: Runtime, stop: threading.Event, worker_id: str) -> None:
    coll = runtime.db[C.REORDER_ALERTS]
    if not callable(getattr(type(coll), "watch", None)):  # e.g. mongomock
        raise ChangeStreamsUnsupported("driver/collection has no watch()")
    token = load_resume_token(runtime)
    try:
        stream = coll.watch(change_pipeline(runtime.realm_id), full_document="updateLookup",
                            resume_after=token, max_await_time_ms=1000)
    except OperationFailure as exc:
        if exc.code in UNSUPPORTED_CODES:
            raise ChangeStreamsUnsupported(str(exc)) from exc
        raise
    except NotImplementedError as exc:
        raise ChangeStreamsUnsupported(str(exc)) from exc
    with stream:
        log.info("reorder_stream_open", resumed=token is not None, worker=worker_id)
        _drain(runtime, worker_id)
        last_maintenance = time.monotonic()
        while not stop.is_set() and stream.alive:
            change = stream.try_next()
            if change is not None:
                alert_id = (change.get("fullDocument") or {}).get("alert_id")
                if alert_id:
                    _process(runtime, alert_id, worker_id)
            save_resume_token(runtime, stream.resume_token)
            if time.monotonic() - last_maintenance > MAINTENANCE_SECONDS:
                _maintenance(runtime)
                _drain(runtime, worker_id)  # catches alerts requeued while a change was being processed
                last_maintenance = time.monotonic()


def _poll(runtime: Runtime, stop: threading.Event, worker_id: str, poll_seconds: float) -> None:
    log.info("reorder_polling", interval=poll_seconds, worker=worker_id)
    last_maintenance = time.monotonic()
    while not stop.is_set():
        _drain(runtime, worker_id)
        if time.monotonic() - last_maintenance > MAINTENANCE_SECONDS:
            _maintenance(runtime)
            last_maintenance = time.monotonic()
        stop.wait(poll_seconds)


def run_worker(runtime: Runtime, stop: threading.Event, *, poll_seconds: float = 5.0,
               worker_id: str | None = None) -> None:
    """Block until ``stop`` is set, processing pending reorder alerts as they appear."""
    worker_id = worker_id or f"reorder-worker-{uuid4().hex[:8]}"
    _maintenance(runtime)
    while not stop.is_set():
        try:
            _watch(runtime, stop, worker_id)
        except ChangeStreamsUnsupported as exc:
            log.warning("reorder_change_streams_unsupported", error=str(exc)[:200])
            _poll(runtime, stop, worker_id, poll_seconds)
            return
        except OperationFailure as exc:
            if exc.code in STALE_TOKEN_CODES:
                log.warning("reorder_resume_token_stale", code=exc.code)
                clear_resume_token(runtime)
                continue
            log.exception("reorder_stream_failed", code=exc.code)
            stop.wait(poll_seconds)
        except PyMongoError:
            log.exception("reorder_stream_error")
            stop.wait(poll_seconds)
    log.info("reorder_worker_stopped", worker=worker_id)
