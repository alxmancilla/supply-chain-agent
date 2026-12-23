from datetime import UTC, datetime
from typing import Any


def utcnow() -> datetime:
    return datetime.now(UTC)


def event(status: str, actor: str, note: str = "", **extra: Any) -> dict[str, Any]:
    """A lifecycle event appended with ``$push`` to ``events[]`` on alerts, returns and approvals."""
    return {"status": status, "actor": actor, "note": note, "at": utcnow(), **extra}
