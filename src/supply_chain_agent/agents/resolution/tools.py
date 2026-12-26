"""Operational lookups for the resolution agent (all realm-scoped)."""

from typing import Any

from pymongo.database import Database

from supply_chain_agent.core.db import C

TRANSFER_SURPLUS_DAYS = 14


def days_of_supply(inv: dict[str, Any]) -> float | None:
    daily = float(inv.get("daily_use") or 0)
    return round(float(inv.get("on_hand", 0)) / daily, 1) if daily > 0 else None


def shipment_snapshot(db: Database, realm_id: str, shipment_id: str | None, product_id: str | None) -> dict[str, Any]:
    scope = {"realm_id": realm_id}
    shipment = None
    if shipment_id:
        shipment = db[C.SHIPMENTS].find_one(scope | {"shipment_id": shipment_id}, {"_id": 0})
    if shipment is None and product_id:
        shipment = db[C.SHIPMENTS].find_one(scope | {"product_id": product_id}, {"_id": 0}, sort=[("eta", 1)])
    product_id = (shipment or {}).get("product_id") or product_id
    if not product_id:
        return {}
    product = db[C.PRODUCTS].find_one(scope | {"product_id": product_id}, {"_id": 0})
    inventory = []
    for inv in db[C.INVENTORY].find(scope | {"product_id": product_id}, {"_id": 0}):
        inv["days_of_supply"] = days_of_supply(inv)
        inventory.append(inv)
    supplier = None
    if shipment and shipment.get("supplier_id"):
        supplier = db[C.SUPPLIERS].find_one(scope | {"supplier_id": shipment["supplier_id"]},
                                            {"_id": 0, "offers": 0})
    po = None
    if shipment and shipment.get("po_id"):
        po = db[C.PURCHASE_ORDERS].find_one(scope | {"po_id": shipment["po_id"]}, {"_id": 0})
    dest_dc = (shipment or {}).get("dc_id")
    return {
        "shipment": shipment,
        "purchase_order": po,
        "product": product,
        "supplier": supplier,
        "inventory": inventory,
        "transfer_options": transfer_options(inventory, dest_dc),
    }


def transfer_surplus(inv: dict[str, Any]) -> int:
    """Units above 14 days of supply. Without a known daily use nothing counts as surplus."""
    daily = float(inv.get("daily_use") or 0)
    if daily <= 0:
        return 0
    return int(float(inv.get("on_hand", 0)) - TRANSFER_SURPLUS_DAYS * daily)


def transfer_options(inventory: list[dict[str, Any]], dest_dc: str | None) -> list[dict[str, Any]]:
    """DCs holding more than 14 days of supply can transfer the surplus (REDIST-NDC-1043 playbook)."""
    out = []
    for inv in inventory:
        if inv["dc_id"] == dest_dc:
            continue
        surplus = transfer_surplus(inv)
        if surplus > 0:
            out.append({"from_dc": inv["dc_id"], "to_dc": dest_dc, "available_units": surplus,
                        "days_of_supply_at_source": inv.get("days_of_supply")})
    return sorted(out, key=lambda o: -o["available_units"])
