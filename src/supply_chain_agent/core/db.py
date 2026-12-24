from collections.abc import Callable
from typing import Any

from pymongo import MongoClient
from pymongo.client_session import ClientSession
from pymongo.database import Database

from supply_chain_agent.core.settings import Settings, get_settings


class C:
    """Collection names. Every operational document carries ``realm_id``."""

    PRODUCTS = "products"
    DISTRIBUTION_CENTERS = "distribution_centers"
    SUPPLIERS = "suppliers"
    INVENTORY = "inventory"
    CONSUMPTION = "consumption_history"
    PURCHASE_ORDERS = "purchase_orders"
    SHIPMENTS = "shipments"
    CARRIERS = "carriers"
    LANES = "lanes"
    CARRIER_LANES = "carrier_lanes"
    KNOWLEDGE = "knowledge_corpus"
    REORDER_ALERTS = "reorder_alerts"
    RETURNS = "returns"
    APPROVALS = "approvals"
    MEMORIES = "memories"
    PROCEDURES = "procedures"
    LOCKS = "resource_locks"
    AGENT_STATE = "agent_state"
    AGENT_RUNS = "agent_runs"
    DEAD_LETTERS = "dead_letters"


def get_client(settings: Settings | None = None) -> MongoClient:
    """Create the process-wide PyMongo client. Driver pool defaults are appropriate for this demo."""
    settings = settings or get_settings()
    return MongoClient(
        settings.mongodb_uri,
        appname="supply-chain-agent",
        serverSelectionTimeoutMS=settings.mongodb_server_selection_timeout_ms,
        tz_aware=True,
    )


def get_database(client: MongoClient, settings: Settings | None = None) -> Database:
    settings = settings or get_settings()
    return client[settings.mongodb_db]


def run_transaction[T](client: Any, enabled: bool, fn: Callable[[ClientSession | None], T]) -> T:
    """Run ``fn`` in a multi-document transaction (``with_transaction`` retries transient errors).

    ``enabled=False`` runs ``fn`` without a session; used by offline tests whose fake client
    has no session support.
    """
    if not enabled:
        return fn(None)
    with client.start_session() as session:
        return session.with_transaction(fn)
