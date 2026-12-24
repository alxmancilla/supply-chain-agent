import logging
from typing import Any

import structlog
from pymongo.database import Database
from pymongo.errors import PyMongoError

from supply_chain_agent.core.db import C
from supply_chain_agent.core.time import utcnow

_configured = False


def configure_logging(json: bool = False, level: int = logging.INFO) -> None:
    global _configured
    if _configured:
        return
    logging.basicConfig(level=level, format="%(message)s")
    renderer = structlog.processors.JSONRenderer() if json else structlog.dev.ConsoleRenderer()
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
    )
    _configured = True


def record_run(db: Database, realm_id: str, agent_id: str, thread_id: str, *, status: str,
               latency_ms: dict[str, float] | None = None, usage: dict[str, int] | None = None,
               degraded: list[str] | None = None, summary: dict[str, Any] | None = None) -> None:
    """Audit trail of agent turns (also the input for live-traffic evaluation)."""
    try:
        db[C.AGENT_RUNS].insert_one({
            "realm_id": realm_id,
            "agent_id": agent_id,
            "thread_id": thread_id,
            "status": status,
            "latency_ms": latency_ms or {},
            "usage": usage or {},
            "degraded": degraded or [],
            "summary": summary or {},
            "created_at": utcnow(),
        })
    except PyMongoError:
        structlog.get_logger().warning("record_run_failed", agent=agent_id, thread_id=thread_id)
