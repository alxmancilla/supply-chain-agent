import json
from datetime import timedelta

import pytest

from supply_chain_agent.core.db import C
from supply_chain_agent.core.time import utcnow
from supply_chain_agent.streaming import kafka_bridge, simulator


def inv(runtime, product_id, dc_id):
    return runtime.db[C.INVENTORY].find_one({"product_id": product_id, "dc_id": dc_id})


def test_apply_inventory_event_is_guarded_and_raises_alert(runtime):
    # NDC-1043 @ DC-TX: on_hand 620, on_order 0, reorder point 260.
    result = simulator.apply_inventory_event(runtime, "NDC-1043", "DC-TX", 400, "dispensing")
    assert result["on_hand"] == 220 and result["alert_id"] and not result["stockout"]
    assert runtime.db[C.CONSUMPTION].count_documents({"meta.product_id": "NDC-1043", "meta.dc_id": "DC-TX",
                                                      "source": "simulator"}) == 1
    again = simulator.apply_inventory_event(runtime, "NDC-1043", "DC-TX", 10, "dispensing")
    assert again["alert_id"] is None  # active alert already exists
    short = simulator.apply_inventory_event(runtime, "NDC-1043", "DC-TX", 10_000, "dispensing")
    assert short["stockout"] and short["quantity"] == 0 and inv(runtime, "NDC-1043", "DC-TX")["on_hand"] == 210
    with pytest.raises(LookupError):
        simulator.apply_inventory_event(runtime, "NOPE", "DC-TX", 1, "dispensing")


def test_tick_creates_alerts_and_delivers_due_orders(runtime):
    runtime.db[C.INVENTORY].update_one({"product_id": "COLD-5120", "dc_id": "DC-TX"}, {"$set": {"on_hand": 151}})
    runtime.db[C.PURCHASE_ORDERS].update_one({"po_id": "PO-9120"},
                                             {"$set": {"expected_at": utcnow() - timedelta(hours=1)}})
    before = inv(runtime, "MED-3110", "DC-CA")
    stats = simulator.tick(runtime, rng_seed=7, samples=50)
    assert len(stats["consumed"]) == runtime.db[C.INVENTORY].count_documents({})
    alerted = {a["product_id"] for a in runtime.db[C.REORDER_ALERTS].find({"alert_id": {"$in": stats["alerts"]}})}
    assert "COLD-5120" in alerted
    assert "MED-3017" not in alerted and "LAB-0331" not in alerted  # seeded alerts still pending
    assert "PO-9120" in stats["delivered"]
    assert runtime.db[C.PURCHASE_ORDERS].find_one({"po_id": "PO-9120"})["status"] == "received"
    after = inv(runtime, "MED-3110", "DC-CA")
    consumed = next(c["quantity"] for c in stats["consumed"] if c["product_id"] == "MED-3110")
    assert after["on_hand"] == before["on_hand"] + 1200 - consumed
    assert after["on_order"] == before["on_order"] - 1200
    assert simulator.deliver_due_orders(runtime) == []  # already received


def test_delivery_pushes_stock_recovered_event(runtime):
    alert_id = "ALERT-MED-3017-DC-TX-seed"
    runtime.db[C.PURCHASE_ORDERS].insert_one({
        "realm_id": runtime.realm_id, "po_id": "PO-R-X", "alert_id": alert_id, "product_id": "MED-3017",
        "dc_id": "DC-TX", "supplier_id": "SUP-STER", "quantity": 1000, "status": "approved",
        "created_at": utcnow(), "expected_at": utcnow() - timedelta(minutes=1)})
    runtime.db[C.INVENTORY].update_one({"product_id": "MED-3017", "dc_id": "DC-TX"}, {"$set": {"on_order": 1000}})
    assert simulator.deliver_due_orders(runtime) == ["PO-R-X"]
    events = runtime.db[C.REORDER_ALERTS].find_one({"alert_id": alert_id})["events"]
    assert events[-1]["status"] == "stock_recovered"
    assert inv(runtime, "MED-3017", "DC-TX")["on_order"] == 0


def test_simulator_state(runtime):
    assert simulator.simulator_state(runtime)["paused"] is False
    state = simulator.set_simulator_state(runtime, paused=True, speed=50)
    assert state["paused"] is True and state["speed"] == 20.0


def test_kafka_handle_message(runtime):
    ok = kafka_bridge.handle_message(runtime, json.dumps({"sku": "NDC-1043", "location": "DC-TX",
                                                          "quantity": 400}).encode())
    assert ok and ok["alert_id"]
    assert kafka_bridge.handle_message(runtime, b"not json") is None
    assert kafka_bridge.handle_message(runtime, {"product_id": "X", "dc_id": "DC-TX", "quantity": 0}) is None
    assert kafka_bridge.handle_message(runtime, {"product_id": "NOPE", "dc_id": "DC-TX", "quantity": 1}) is None
    assert runtime.db[C.DEAD_LETTERS].count_documents({"type": "kafka_message"}) == 3
