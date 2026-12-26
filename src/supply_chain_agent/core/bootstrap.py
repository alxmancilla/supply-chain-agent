"""Idempotent Atlas setup: collections, B-tree/TTL indexes, search indexes, seed, readiness checks."""

from dataclasses import dataclass
from time import monotonic, sleep
from typing import Any

from pymongo import ASCENDING, DESCENDING
from pymongo.database import Database
from pymongo.errors import CollectionInvalid, OperationFailure, PyMongoError
from pymongo.operations import SearchIndexModel

from supply_chain_agent.core.db import C, get_client, get_database
from supply_chain_agent.core.memory import MEMORY_INDEX
from supply_chain_agent.core.procedures import PROCEDURE_INDEX
from supply_chain_agent.core.settings import Settings, get_settings

KNOWLEDGE_VECTOR_INDEX = "knowledge_corpus_autoembed"
KNOWLEDGE_TEXT_INDEX = "knowledge_corpus_text"
RETURNS_VECTOR_INDEX = "returns_autoembed"
SUPPLIERS_TEXT_INDEX = "suppliers_text"


@dataclass(frozen=True)
class SearchIndexSpec:
    collection: str
    name: str
    kind: str  # "vectorSearch" | "search"
    definition: dict[str, Any]


def autoembed(path: str, model: str, filters: tuple[str, ...]) -> dict[str, Any]:
    return {
        "fields": [
            {"type": "autoEmbed", "modality": "text", "path": path, "model": model},
            *({"type": "filter", "path": f} for f in filters),
        ]
    }


def search_index_specs(settings: Settings) -> list[SearchIndexSpec]:
    model = settings.atlas_embedding_model
    return [
        SearchIndexSpec(C.KNOWLEDGE, KNOWLEDGE_VECTOR_INDEX, "vectorSearch",
                        autoembed("text", model, ("realm_id", "doc_type"))),
        SearchIndexSpec(C.KNOWLEDGE, KNOWLEDGE_TEXT_INDEX, "search", {
            "mappings": {"dynamic": False, "fields": {
                "text": {"type": "string"}, "title": {"type": "string"},
                "realm_id": {"type": "token"}, "doc_type": {"type": "token"},
            }},
        }),
        SearchIndexSpec(C.MEMORIES, MEMORY_INDEX, "vectorSearch",
                        autoembed("content", model, ("realm_id", "agent_id", "user_id", "kind", "tombstoned"))),
        SearchIndexSpec(C.PROCEDURES, PROCEDURE_INDEX, "vectorSearch",
                        autoembed("text", model, ("realm_id", "agent_id", "status", "category"))),
        SearchIndexSpec(C.RETURNS, RETURNS_VECTOR_INDEX, "vectorSearch",
                        autoembed("case_text", model, ("realm_id", "category", "product_id"))),
        SearchIndexSpec(C.SUPPLIERS, SUPPLIERS_TEXT_INDEX, "search", {
            "mappings": {"dynamic": False, "fields": {
                "name": {"type": "string"}, "notes": {"type": "string"},
                "product_ids": {"type": "token"}, "realm_id": {"type": "token"},
            }},
        }),
    ]


BTREE_INDEXES: dict[str, list[tuple[list[tuple[str, int]], dict[str, Any]]]] = {
    C.PRODUCTS: [([("realm_id", 1), ("product_id", 1)], {"unique": True})],
    C.DISTRIBUTION_CENTERS: [([("realm_id", 1), ("dc_id", 1)], {"unique": True})],
    C.SUPPLIERS: [([("realm_id", 1), ("supplier_id", 1)], {"unique": True}),
                  ([("realm_id", 1), ("product_ids", 1)], {})],
    C.INVENTORY: [([("realm_id", 1), ("product_id", 1), ("dc_id", 1)], {"unique": True})],
    C.PURCHASE_ORDERS: [([("realm_id", 1), ("po_id", 1)], {"unique": True}),
                        ([("realm_id", 1), ("alert_id", 1)], {"unique": True, "partialFilterExpression":
                                                              {"alert_id": {"$type": "string"}}}),
                        ([("realm_id", 1), ("product_id", 1), ("dc_id", 1), ("status", 1)], {}),
                        ([("realm_id", 1), ("status", 1), ("expected_at", 1)], {})],
    C.SHIPMENTS: [([("realm_id", 1), ("shipment_id", 1)], {"unique": True}),
                  ([("realm_id", 1), ("product_id", 1)], {})],
    C.CARRIERS: [([("realm_id", 1), ("carrier_id", 1)], {"unique": True})],
    C.LANES: [([("realm_id", 1), ("lane_id", 1)], {"unique": True}),
              ([("realm_id", 1), ("origin_state", 1)], {})],
    C.CARRIER_LANES: [([("realm_id", 1), ("lane_id", 1), ("carrier_id", 1)], {"unique": True})],
    C.KNOWLEDGE: [([("realm_id", 1), ("doc_id", 1)], {"unique": True})],
    C.REORDER_ALERTS: [([("realm_id", 1), ("alert_id", 1)], {"unique": True}),
                       ([("realm_id", 1), ("status", 1), ("created_at", 1)], {}),
                       ([("realm_id", 1), ("product_id", 1), ("dc_id", 1), ("status", 1)], {})],
    C.RETURNS: [([("realm_id", 1), ("return_id", 1)], {"unique": True}),
                ([("realm_id", 1), ("facility_id", 1), ("created_at", -1)], {}),
                ([("realm_id", 1), ("category", 1), ("created_at", -1)], {}),
                ([("realm_id", 1), ("supplier_id", 1), ("created_at", -1)], {})],
    C.APPROVALS: [([("realm_id", 1), ("approval_id", 1)], {"unique": True}),
                  ([("realm_id", 1), ("status", 1), ("requested_at", -1)], {})],
    C.MEMORIES: [([("realm_id", 1), ("memory_id", 1)], {"unique": True}),
                 ([("realm_id", 1), ("agent_id", 1), ("kind", 1), ("created_at", -1)], {}),
                 ([("expires_at", 1)], {"expireAfterSeconds": 0})],
    C.PROCEDURES: [([("realm_id", 1), ("rule_id", 1)], {"unique": True}),
                   ([("realm_id", 1), ("agent_id", 1), ("status", 1), ("weight", -1)], {})],
    C.LOCKS: [([("key", 1)], {"unique": True}), ([("expires_at", 1)], {"expireAfterSeconds": 0})],
    C.AGENT_RUNS: [([("realm_id", 1), ("agent_id", 1), ("created_at", -1)], {})],
    C.DEAD_LETTERS: [([("realm_id", 1), ("type", 1), ("resolved", 1)], {})],
}


# Last line of defence: the database refuses negative stock whatever the application code does.
VALIDATORS: dict[str, dict[str, Any]] = {
    C.INVENTORY: {"$jsonSchema": {
        "bsonType": "object",
        "required": ["realm_id", "product_id", "dc_id", "on_hand"],
        "properties": {"on_hand": {"bsonType": ["int", "long", "double", "decimal"], "minimum": 0}},
    }},
}


def ensure_collections(db: Database) -> list[str]:
    created = []
    try:
        db.create_collection(C.CONSUMPTION, timeseries={"timeField": "ts", "metaField": "meta",
                                                        "granularity": "hours"})
        created.append(C.CONSUMPTION)
    except CollectionInvalid:
        pass
    for name, validator in VALIDATORS.items():
        try:
            db.create_collection(name, validator=validator, validationLevel="strict", validationAction="error")
            created.append(name)
        except CollectionInvalid:
            db.command("collMod", name, validator=validator, validationLevel="strict", validationAction="error")
    return created


def ensure_btree_indexes(db: Database) -> list[str]:
    names = []
    for collection, specs in BTREE_INDEXES.items():
        for keys, options in specs:
            normalized = [(k, ASCENDING if d == 1 else DESCENDING) for k, d in keys]
            names.append(f"{collection}.{db[collection].create_index(normalized, **options)}")
    return names


def _find_search_index(collection: Any, name: str) -> dict[str, Any] | None:
    try:
        return next((i for i in collection.list_search_indexes(name) if i.get("name") == name), None)
    except (OperationFailure, PyMongoError):
        return None


def ensure_search_index(db: Database, spec: SearchIndexSpec) -> str:
    coll = db[spec.collection]
    existing = _find_search_index(coll, spec.name)
    if existing is None:
        coll.create_search_index(SearchIndexModel(definition=spec.definition, name=spec.name, type=spec.kind))
        return f"created:{spec.collection}.{spec.name}"
    current = existing.get("latestDefinition") or existing.get("definition") or {}
    if current and _differs(spec, current):
        coll.update_search_index(spec.name, spec.definition)
        return f"updated:{spec.collection}.{spec.name}"
    return f"exists:{spec.collection}.{spec.name}"


def _differs(spec: SearchIndexSpec, current: dict[str, Any]) -> bool:
    if spec.kind == "vectorSearch":
        def summary(defn: dict) -> set[tuple[str, str, str]]:
            return {(f.get("type", ""), f.get("path", ""), f.get("model", "")) for f in defn.get("fields", [])}
        return summary(spec.definition) != summary(current)
    return spec.definition.get("mappings") != current.get("mappings")


def ensure_search_indexes(db: Database, settings: Settings) -> list[str]:
    return [ensure_search_index(db, spec) for spec in search_index_specs(settings)]


def search_index_status(db: Database, settings: Settings) -> dict[str, str]:
    status = {}
    for spec in search_index_specs(settings):
        found = _find_search_index(db[spec.collection], spec.name)
        if found is None:
            status[spec.name] = "MISSING"
        elif found.get("queryable") is True:
            status[spec.name] = "QUERYABLE"
        else:
            status[spec.name] = str(found.get("status") or "PENDING")
    return status


def _check(name: str, ok: bool, detail: str) -> dict[str, Any]:
    return {"name": name, "ok": ok, "detail": detail}


def doctor_report(settings: Settings | None = None, db: Database | None = None) -> list[dict[str, Any]]:
    """Non-sensitive readiness checks. Never prints secrets."""
    settings = settings or get_settings()
    checks = [
        _check("llm_api_key", settings.llm_api_key_configured,
               "configured" if settings.llm_api_key_configured else "missing or placeholder"),
        _check("llm_model", True, settings.effective_llm_model),
        _check("llm_fallback", True, "configured" if settings.fallback_configured else "not configured"),
    ]
    client = None
    try:
        if db is None:
            client = get_client(settings)
            db = get_database(client, settings)
            client.admin.command("ping")
        checks.append(_check("mongodb_connection", True, f"connected to {settings.mongodb_db!r}"))
        scope = {"realm_id": settings.realm_id}
        missing = [c for c in (C.PRODUCTS, C.SHIPMENTS, C.KNOWLEDGE, C.INVENTORY, C.RETURNS, C.PROCEDURES)
                   if db[c].count_documents(scope, limit=1) == 0]
        checks.append(_check("seed_data", not missing,
                             f"missing: {', '.join(missing)}; run `supply-chain-agent validate`" if missing
                             else "realm data present"))
        status = search_index_status(db, settings)
        not_ready = {k: v for k, v in status.items() if v != "QUERYABLE"}
        checks.append(_check("search_indexes", not not_ready,
                             "all queryable" if not not_ready
                             else "; ".join(f"{k}={v}" for k, v in sorted(not_ready.items()))))
    except PyMongoError as exc:
        checks.append(_check("mongodb_connection", False, exc.__class__.__name__))
    finally:
        if client is not None:
            client.close()
    return checks


def doctor_ok(checks: list[dict[str, Any]]) -> bool:
    return all(c["ok"] for c in checks)


def validate(settings: Settings | None = None, *, reset: bool = False, wait_indexes_seconds: int = 0,
             poll_seconds: int = 10) -> dict[str, Any]:
    from supply_chain_agent.domain.seed import seed

    settings = settings or get_settings()
    client = get_client(settings)
    try:
        db = get_database(client, settings)
        client.admin.command("ping")
        result: dict[str, Any] = {
            "collections": ensure_collections(db),
            "btree_indexes": len(ensure_btree_indexes(db)),
            "seeded": seed(db, settings, reset=reset),
            "search_indexes": ensure_search_indexes(db, settings),
        }
        deadline = monotonic() + max(wait_indexes_seconds, 0)
        checks = doctor_report(settings, db)
        while not doctor_ok(checks) and monotonic() < deadline:
            sleep(max(poll_seconds, 1))
            checks = doctor_report(settings, db)
    finally:
        client.close()
    return {**result, "checks": checks, "ok": doctor_ok(checks)}
