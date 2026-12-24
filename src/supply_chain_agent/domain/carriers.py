"""Carrier/lane knowledge graph queries.

Nodes: ``carriers`` and ``lanes``. Edges: ``carrier_lanes`` (a carrier serves a lane, carrying the SLA).
* :func:`carrier_options` — one hop: carriers serving a lane, joined with SLA and carrier facts,
  filtered by multi-constraint requirements (weight, surcharge, cold chain).
* :func:`routes` — multi-hop: ``$graphLookup`` over lanes (dest_state → origin_state) to find
  transfer routes when no direct lane exists.
"""

from typing import Any

from pymongo.database import Database

from supply_chain_agent.core.db import C


def carrier_options(
    db: Database,
    realm_id: str,
    lane_id: str,
    *,
    weight_lb: float | None = None,
    max_surcharge: float | None = None,
    cold_chain: bool = False,
    limit: int = 8,
) -> list[dict[str, Any]]:
    match: dict[str, Any] = {"realm_id": realm_id, "lane_id": lane_id}
    if max_surcharge is not None:
        match["surcharge_rate"] = {"$lte": max_surcharge}
    if weight_lb is not None:
        match["max_weight_lb"] = {"$gte": weight_lb}
    pipeline: list[dict[str, Any]] = [
        {"$match": match},
        {"$lookup": {"from": C.CARRIERS, "localField": "carrier_id", "foreignField": "carrier_id", "as": "carrier"}},
        {"$unwind": "$carrier"},
        {"$match": {"carrier.realm_id": realm_id}},
    ]
    if cold_chain:
        pipeline.append({"$match": {"carrier.cold_chain_certified": True}})
    pipeline += [
        {"$sort": {"priority": 1, "transit_hours": 1}},
        {"$limit": limit},
        {
            "$project": {
                "_id": 0,
                "carrier_id": 1,
                "lane_id": 1,
                "carrier_name": "$carrier.name",
                "tier": "$carrier.tier",
                "cold_chain_certified": "$carrier.cold_chain_certified",
                "transit_hours": 1,
                "surcharge_rate": 1,
                "max_weight_lb": 1,
                "base_rate_usd": 1,
                "priority": 1,
                "source_doc": 1,
            }
        },
    ]
    return list(db[C.CARRIER_LANES].aggregate(pipeline))


def routes(db: Database, realm_id: str, origin_state: str, dest_state: str, max_transfers: int = 1) -> list[dict]:
    """Lane sequences from ``origin_state`` to ``dest_state`` with up to ``max_transfers`` transfers."""
    pipeline = [
        {"$match": {"realm_id": realm_id, "origin_state": origin_state}},
        {
            "$graphLookup": {
                "from": C.LANES,
                "startWith": "$dest_state",
                "connectFromField": "dest_state",
                "connectToField": "origin_state",
                "as": "onward",
                "maxDepth": max(max_transfers - 1, 0),
                "depthField": "depth",
                "restrictSearchWithMatch": {"realm_id": realm_id},
            }
        },
        {"$project": {"_id": 0, "lane_id": 1, "origin_state": 1, "dest_state": 1, "distance_mi": 1,
                      "onward.lane_id": 1, "onward.origin_state": 1, "onward.dest_state": 1,
                      "onward.distance_mi": 1, "onward.depth": 1}},
    ]
    out: list[dict[str, Any]] = []
    for first in db[C.LANES].aggregate(pipeline):
        if first["dest_state"] == dest_state:
            out.append({"lanes": [first["lane_id"]], "distance_mi": first["distance_mi"], "transfers": 0})
            continue
        if first["origin_state"] == first["dest_state"]:
            continue
        for nxt in first.get("onward", []):
            if nxt["dest_state"] == dest_state and nxt["origin_state"] == first["dest_state"]:
                out.append({
                    "lanes": [first["lane_id"], nxt["lane_id"]],
                    "distance_mi": first["distance_mi"] + nxt["distance_mi"],
                    "transfers": 1,
                })
    return sorted(out, key=lambda r: (r["transfers"], r["distance_mi"]))


def estimate_cost(option: dict[str, Any], weight_lb: float) -> float:
    base = float(option.get("base_rate_usd", 0) or 0)
    per_lb = 0.35 if option.get("tier") == "premium" else 0.22
    return round((base + per_lb * weight_lb) * (1 + float(option.get("surcharge_rate", 0) or 0)), 2)
