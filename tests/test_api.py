import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from supply_chain_agent.api.app import create_app
from supply_chain_agent.core.db import C
from supply_chain_agent.core.llm import LLM
from tests.fakes import ScriptedChat

EXPEDITE = {"action": "expedite", "shipment_id": "SH-1043", "carrier_id": "CAR-A", "rationale": "3-day delay"}


@pytest.fixture
def client(runtime):
    def respond(system, user):
        if "JSON schema" in system and "ActionProposal" in system:
            return EXPEDITE
        return "Expedite SH-1043 via Carrier A [SOP-EXP-01]."

    runtime.set_llm(LLM(ScriptedChat(respond), runtime.breaker))
    return TestClient(create_app())


def test_health_and_metrics_are_open(client):
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/metrics").status_code == 200


def test_api_key_enforced_when_configured(client, runtime):
    runtime.settings.api_key = SecretStr("s3cret")
    assert client.get("/overview").status_code == 401
    assert client.get("/overview", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/overview", headers={"X-API-Key": "s3cret"}).status_code == 200


def test_resolution_chat_and_inbox_decision_resume_the_thread(client, runtime):
    turn = client.post("/resolution/chat", json={"message": "SH-1043 is late, expedite?", "thread_id": "api-1"}).json()
    assert turn["status"] == "awaiting_approval"
    approval_id = turn["approval"]["approval_id"]
    inbox = client.get("/approvals").json()
    assert [a["approval_id"] for a in inbox] == [approval_id]

    result = client.post(f"/approvals/{approval_id}/decision", json={"approved": True, "decided_by": "dir"}).json()
    assert result["approval"]["status"] == "executed"
    assert result["turn"]["data"]["outcome"]["status"] == "executed"
    assert client.post(f"/approvals/{approval_id}/decision", json={"approved": True}).status_code == 409
    assert runtime.db[C.SHIPMENTS].find_one({"shipment_id": "SH-1043"})["carrier_id"] == "CAR-A"


def test_threadless_rule_proposal_is_activated_from_inbox(client, runtime):
    rule = runtime.procedures.propose("reorder", "Prefer SUP-STER for MED-0084 at DC-TX.", source="extractor")
    client.post(f"/approvals/{rule['approval_id']}/decision", json={"approved": True, "decided_by": "proc"})
    assert runtime.procedures.get(rule["rule_id"])["status"] == "active"
    assert any(r["rule_id"] == rule["rule_id"] for r in client.get("/procedures?agent_id=reorder").json())


def test_unknown_resources_and_validation(client):
    assert client.get("/approvals/apr-missing").status_code == 404
    assert client.get("/returns/RET-NOPE").status_code == 404
    assert client.post("/resolution/chat", json={"message": ""}).status_code == 422
    assert client.post("/returns", json={"facility_id": "F", "reason": "x"}).status_code == 422


def test_reorder_routes(client, runtime):
    rec = {"supplier_id": "SUP-STER", "quantity": 780, "unit_price": 5.6, "expedite": False,
           "confidence": "high", "rationale": "Cover gap per POL-REORDER-03", "applied_rule_ids": [],
           "source_ids": []}
    runtime.set_llm(LLM(ScriptedChat(lambda s, u: rec), runtime.breaker))
    inventory = client.get("/inventory").json()
    assert any(r["product_id"] == "MED-3017" and r["below_rop"] for r in inventory)
    turn = client.post("/reorder/alerts/ALERT-MED-3017-DC-TX-seed/process").json()
    assert turn["status"] == "completed"
    pos = client.get("/purchase-orders", params={"status": "approved"}).json()
    assert any(p["alert_id"] == "ALERT-MED-3017-DC-TX-seed" for p in pos)
    assert client.post("/reorder/alerts/ALERT-MED-3017-DC-TX-seed/process").json()["status"] == "failed"
    stats = client.post("/simulator/tick").json()
    assert {"consumed", "alerts", "delivered"} <= set(stats)


def test_data_routes(client):
    assert len(client.get("/shipments").json()) == 3
    options = client.get("/carriers/options", params={"lane_id": "tx-ca", "weight_lb": 1000, "cold_chain": True})
    assert all(o["cold_chain_certified"] for o in options.json()["options"])
    overview = client.get("/overview").json()
    assert overview["delayed_shipments"] == 3 and overview["active_rules"] == 5
    assert len(client.get("/returns").json()) == 12
