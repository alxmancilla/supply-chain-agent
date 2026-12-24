"""MCP server exposing the agents and their data as tools (official ``mcp`` SDK).

Run with ``supply-chain-agent mcp`` (stdio) or ``supply-chain-agent mcp --transport streamable-http``.
State-changing work still goes through the approvals inbox: tools can request approvals, never bypass them.
"""

from typing import Any

from mcp.server.mcpserver import MCPServer

from supply_chain_agent import services
from supply_chain_agent.agents.resolution.graph import KNOWLEDGE_SPEC
from supply_chain_agent.agents.resolution.tools import shipment_snapshot
from supply_chain_agent.core.db import C
from supply_chain_agent.core.runtime import get_runtime

server = MCPServer(
    name="supply-chain-agent",
    instructions="Healthcare distribution operations: shipments, carriers, replenishment, returns and approvals. "
                 "Actions that change business state are submitted for human approval.",
)


@server.tool()
def search_knowledge(query: str, limit: int = 5) -> list[dict[str, Any]]:
    """Search SOPs, contracts, route guides and policies (Atlas hybrid search + rerank)."""
    rt = get_runtime()
    result = rt.search(rt.db[C.KNOWLEDGE], KNOWLEDGE_SPEC, query, rt.settings, {"realm_id": rt.realm_id}, limit)
    return [{"doc_id": h.get("doc_id"), "title": h.get("title"), "text": h.get("text"), "score": h.get("_score")}
            for h in result.hits]


@server.tool()
def get_shipment(shipment_id: str) -> dict[str, Any]:
    """Shipment, purchase order, product, supplier, inventory by DC and inter-DC transfer options."""
    rt = get_runtime()
    return shipment_snapshot(rt.db, rt.realm_id, shipment_id.upper(), None)


@server.tool()
def carrier_options(lane_id: str, weight_lb: float | None = None, cold_chain: bool = False) -> dict[str, Any]:
    """Carriers serving a lane (e.g. TX-AZ) with SLA, surcharge and estimated cost; alternative routes if none."""
    return services.carrier_options(get_runtime(), lane_id.upper(), weight_lb, cold_chain)


@server.tool()
def ask_resolution_agent(message: str, thread_id: str = "mcp") -> dict[str, Any]:
    """Ask the shipment resolution agent. Proposed actions come back as pending approvals."""
    from supply_chain_agent.agents.resolution import service

    return service.chat(get_runtime(), thread_id, message).model_dump(mode="json")


@server.tool()
def inventory_status(product_id: str | None = None) -> list[dict[str, Any]]:
    """Inventory by DC with days of stock and below-reorder-point flags."""
    from supply_chain_agent.agents.reorder import service

    rows = service.inventory_view(get_runtime())
    return [r for r in rows if not product_id or r.get("product_id") == product_id.upper()]


@server.tool()
def submit_return(facility_id: str, order_id: str, product_id: str, lot_id: str, reason: str,
                  order_value: float, recall_notice: bool = False) -> dict[str, Any]:
    """Submit a customer return for classification, triage and disposition."""
    from supply_chain_agent.agents.returns import service
    from supply_chain_agent.agents.returns.schemas import ReturnRequest

    req = ReturnRequest(facility_id=facility_id, order_id=order_id, product_id=product_id, lot_id=lot_id,
                        reason=reason, order_value=order_value, recall_notice=recall_notice)
    return service.submit_return(get_runtime(), req).model_dump(mode="json")


@server.tool()
def returns_root_cause(product_id: str | None = None, supplier_id: str | None = None, days: int = 90) -> dict:
    """Root-cause analysis of returns (category counts, top lots, weekly trend, narrative)."""
    from supply_chain_agent.agents.returns import service
    from supply_chain_agent.agents.returns.schemas import RootCauseRequest

    return service.root_cause(get_runtime(), RootCauseRequest(product_id=product_id, supplier_id=supplier_id,
                                                              days=days))


@server.tool()
def list_pending_approvals(agent_id: str | None = None) -> list[dict[str, Any]]:
    """Approvals waiting for a human decision across all agents."""
    return [{k: v for k, v in a.items() if k != "events"}
            for a in get_runtime().approvals.list_approvals("pending", agent_id)]


def main(transport: str = "stdio") -> None:
    server.run(transport=transport)  # type: ignore[arg-type]


if __name__ == "__main__":
    main()
