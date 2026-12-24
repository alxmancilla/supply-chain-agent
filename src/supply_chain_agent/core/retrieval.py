"""Atlas retrieval: autoEmbed ``$vectorSearch``, hybrid ``$rankFusion`` with ``$search``, native ``$rerank``.

Every query degrades gracefully: hybrid+rerank → vector+rerank → hybrid → vector. Atlas
rejects unsupported stages with ``OperationFailure``; the next variant is tried and the
variant actually used is reported back so the agent can surface it as ``degraded``.
"""

from dataclasses import dataclass
from typing import Any

from pymongo.collection import Collection
from pymongo.errors import OperationFailure

from supply_chain_agent.core.settings import Settings


@dataclass(frozen=True)
class SearchSpec:
    vector_index: str
    path: str
    text_index: str | None = None
    project: tuple[str, ...] = ()


@dataclass
class SearchResult:
    hits: list[dict[str, Any]]
    variant: str


def vector_stage(spec: SearchSpec, query: str, settings: Settings, filter_: dict[str, Any], limit: int) -> dict:
    return {
        "$vectorSearch": {
            "index": spec.vector_index,
            "path": spec.path,
            "query": query,
            "model": settings.atlas_embedding_model,
            "numCandidates": max(limit * 20, 100),
            "limit": limit,
            "filter": filter_,
        }
    }


def text_stages(spec: SearchSpec, query: str, filter_: dict[str, Any], limit: int) -> list[dict]:
    filters = [{"equals": {"path": key, "value": value}}
               for key, value in filter_.items() if not isinstance(value, dict)]
    return [
        {
            "$search": {
                "index": spec.text_index,
                "compound": {"must": [{"text": {"query": query, "path": spec.path}}], "filter": filters},
            }
        },
        {"$limit": limit},
    ]


def build_pipeline(
    spec: SearchSpec,
    query: str,
    settings: Settings,
    filter_: dict[str, Any],
    limit: int,
    *,
    hybrid: bool,
    rerank: bool,
) -> list[dict[str, Any]]:
    candidates = limit * 4 if rerank else limit
    if hybrid and spec.text_index:
        pipeline: list[dict[str, Any]] = [
            {
                "$rankFusion": {
                    "input": {
                        "pipelines": {
                            "vector": [vector_stage(spec, query, settings, filter_, candidates)],
                            "text": text_stages(spec, query, filter_, candidates),
                        }
                    },
                    "combination": {
                        "weights": {"vector": settings.hybrid_vector_weight, "text": settings.hybrid_text_weight}
                    },
                }
            },
            {"$addFields": {"_score": {"$meta": "score"}}},
        ]
    else:
        pipeline = [
            vector_stage(spec, query, settings, filter_, candidates),
            {"$addFields": {"_score": {"$meta": "vectorSearchScore"}}},
        ]
    if rerank:
        pipeline += [
            {
                "$rerank": {
                    "model": settings.atlas_rerank_model,
                    "query": {"text": query},
                    "numDocsToRerank": min(candidates, 1000),
                    "path": spec.path,
                }
            },
            {"$addFields": {"_score": {"$meta": "score"}}},
        ]
    pipeline.append({"$limit": limit})
    projection: dict[str, Any] = {"_id": 0, "_score": 1, spec.path: 1}
    projection.update({field: 1 for field in spec.project})
    pipeline.append({"$project": projection})
    return pipeline


def variants(spec: SearchSpec, settings: Settings) -> list[tuple[str, bool, bool]]:
    hybrid = settings.atlas_hybrid_enabled and spec.text_index is not None
    rerank = settings.atlas_native_rerank_enabled
    ordered = [
        ("hybrid+rerank", hybrid, rerank),
        ("vector+rerank", False, rerank),
        ("hybrid", hybrid, False),
        ("vector", False, False),
    ]
    seen: set[tuple[bool, bool]] = set()
    out = []
    for name, h, r in ordered:
        if (h, r) in seen or (name.startswith("hybrid") and not h) or (name.endswith("rerank") and not r):
            continue
        seen.add((h, r))
        out.append((name, h, r))
    return out


def search(
    collection: Collection,
    spec: SearchSpec,
    query: str,
    settings: Settings,
    filter_: dict[str, Any],
    limit: int = 5,
) -> SearchResult:
    limit = max(1, min(int(limit), 25))
    last_exc: OperationFailure | None = None
    for name, hybrid, rerank in variants(spec, settings):
        pipeline = build_pipeline(spec, query, settings, filter_, limit, hybrid=hybrid, rerank=rerank)
        try:
            return SearchResult(list(collection.aggregate(pipeline)), name)
        except OperationFailure as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc
