import pytest

from supply_chain_agent.agents.resolution import service
from supply_chain_agent.agents.resolution.intents import extract_entities, heuristic_intent
from supply_chain_agent.core.approvals import ApprovalDecision
from supply_chain_agent.core.db import C
from supply_chain_agent.core.llm import LLM
from tests.fakes import ScriptedChat

EXPEDITE = {
    "action": "expedite", "shipment_id": "SH-1043", "carrier_id": "CAR-A",
    "rationale": "Delay of 3 days on oncology product; premium carrier per SOP-EXP-01.",
    "source_ids": ["SOP-EXP-01", "RG-TX-AZ"],
}


def responder(plan: dict):
    def respond(system: str, user: str):
        if "JSON schema" in system and "ActionProposal" in system or '"action"' in system and "JSON schema" in system:
            return plan
        return "Expedite SH-1043 with Carrier A per [SOP-EXP-01] and [RG-TX-AZ]."
    return respond


@pytest.fixture
def use(runtime):
    def _use(fn):
        runtime.set_llm(LLM(ScriptedChat(fn), runtime.breaker))
    return _use


def test_intents_and_entities():
    assert heuristic_intent("SH-1043 is late, what should we do?") == "shipment"
    assert heuristic_intent("Going forward, always use Carrier C for insulin") == "rule"
    assert heuristic_intent("Which carriers serve TX-AZ?") == "carrier"
    e = extract_entities("Move 18,000 lbs of insulin from DC-TX on TX-CA")
    assert e["lane_id"] == "TX-CA" and e["weight_lb"] == 18000 and e["cold_chain"] is True
    assert "lane_id" not in extract_entities("Stock at DC-TX")


def test_expedite_pauses_for_approval_then_executes(runtime, use):
    use(responder(EXPEDITE))
    turn = service.chat(runtime, "t1", "SH-1043 is late. Should we expedite?")
    assert turn.status == "awaiting_approval"
    assert turn.approval["kind"] == "expedite"
    assert turn.approval["amount_usd"] > 0  # cost filled from the carrier graph
    assert "SOP-EXP-01" in turn.data["citations"]
    approval_id = turn.approval["approval_id"]
    assert runtime.approvals.get(approval_id)["status"] == "pending"
    shipment = runtime.db[C.SHIPMENTS].find_one({"shipment_id": "SH-1043"})
    assert shipment["carrier_id"] == "CAR-B"  # nothing changed yet

    done = service.resume(runtime, "t1", ApprovalDecision(approved=True, decided_by="ops.director"))
    assert done.status == "completed"
    assert done.data["outcome"]["status"] == "executed"
    assert runtime.approvals.get(approval_id)["status"] == "executed"
    shipment = runtime.db[C.SHIPMENTS].find_one({"shipment_id": "SH-1043"})
    assert shipment["carrier_id"] == "CAR-A" and shipment["status"] == "expedited"
    assert runtime.db[C.MEMORIES].count_documents({"agent_id": "resolution", "kind": "episodic",
                                                   "metadata.outcome": "executed"}) == 1


def test_rejection_is_recorded_and_changes_nothing(runtime, use):
    use(responder(EXPEDITE))
    turn = service.chat(runtime, "t2", "SH-1043 is late. Expedite?")
    done = service.resume(runtime, "t2", ApprovalDecision(approved=False, decided_by="ops", note="too costly"))
    assert done.data["outcome"]["status"] == "rejected"
    stored = runtime.approvals.get(turn.approval["approval_id"])
    assert stored["status"] == "rejected" and stored["note"] == "too costly"
    assert runtime.db[C.SHIPMENTS].find_one({"shipment_id": "SH-1043"})["carrier_id"] == "CAR-B"


def test_cold_chain_guardrail_blocks_uncertified_carrier(runtime, use):
    plan = {**EXPEDITE, "shipment_id": "SH-2048", "carrier_id": "CAR-B"}
    use(responder(plan))
    turn = service.chat(runtime, "t3", "SH-2048 is on temperature hold, expedite a replacement?")
    assert turn.status == "completed"
    assert turn.data["proposal"]["action"] == "none"
    assert any(d.startswith("proposal_blocked:carrier_not_on_lane") for d in turn.degraded)
    assert all(o["cold_chain_certified"] for o in turn.data["evidence"]["carriers"])


def test_standing_rule_becomes_active_after_approval(runtime, use):
    plan = {"action": "standing_rule", "rule": "Always use Carrier C for insulin on TX-CA.",
            "pattern": "Insulin moving TX-CA", "category": "carrier"}
    use(responder(plan))
    turn = service.chat(runtime, "t4", "Going forward, always use Carrier C for insulin on TX-CA.")
    assert turn.approval["kind"] == "procedure"
    service.resume(runtime, "t4", ApprovalDecision(approved=True, decided_by="planner"))
    rules = runtime.procedures.list_rules("resolution")
    assert any(r["rule"] == plan["rule"] and r["status"] == "active" for r in rules)


def test_per_turn_state_does_not_leak(runtime, use):
    use(responder(EXPEDITE))
    service.chat(runtime, "t5", "SH-1043 is late. Expedite?")
    service.resume(runtime, "t5", ApprovalDecision(approved=True))
    use(lambda s, u: "Per [POL-RET-01] unopened product within 90 days is credited.")
    turn = service.chat(runtime, "t5", "What does the returns policy say?")
    assert turn.data["intent"] == "policy"
    assert turn.data["proposal"] is None and turn.data["outcome"] is None
    assert turn.data["evidence"]["carriers"] == []
    assert set(turn.latency_ms) <= {"classify", "retrieve_knowledge", "retrieve_procedures", "reflect", "respond",
                                    "save_memory"}
    assert turn.usage["calls"] == 1


def test_retrieval_failure_degrades_instead_of_failing(runtime, use):
    use(responder({"action": "none"}))

    def broken(*args, **kwargs):
        raise RuntimeError("atlas down")

    runtime.memory._search = broken
    turn = service.chat(runtime, "t6", "SH-1043 is late, what do you recommend?")
    assert turn.status == "completed"
    assert "retrieve_memories:RuntimeError" in turn.degraded


TRANSFER = {
    "action": "reallocation", "product_id": "NDC-1043", "from_dc": "DC-TX", "to_dc": "DC-AZ", "quantity": 150,
    "rationale": "DC-TX holds more than 14 days of supply; transfer per REDIST-NDC-1043.",
    "source_ids": ["REDIST-NDC-1043"],
}


def stock(runtime, dc_id):
    return runtime.db[C.INVENTORY].find_one({"product_id": "NDC-1043", "dc_id": dc_id})


def test_transfer_moves_stock_once_after_approval(runtime, use):
    use(responder(TRANSFER))
    turn = service.chat(runtime, "t7", "SH-1043 is late. Can we transfer stock from DC-TX?")
    assert turn.status == "awaiting_approval" and turn.approval["kind"] == "reallocation"
    done = service.resume(runtime, "t7", ApprovalDecision(approved=True, decided_by="ops.director"))
    assert done.data["outcome"]["status"] == "executed"
    assert stock(runtime, "DC-TX")["on_hand"] == 620 - 150
    assert stock(runtime, "DC-AZ")["on_order"] == 300 + 150
    assert runtime.approvals.get(turn.approval["approval_id"])["status"] == "executed"


def test_transfer_is_refused_when_stock_fell_while_waiting(runtime, use):
    use(responder({**TRANSFER, "quantity": 100}))
    turn = service.chat(runtime, "t8", "SH-1043 is late. Can we transfer stock from DC-TX?")
    assert turn.status == "awaiting_approval"
    runtime.db[C.INVENTORY].update_one({"product_id": "NDC-1043", "dc_id": "DC-TX"}, {"$set": {"on_hand": 30}})
    done = service.resume(runtime, "t8", ApprovalDecision(approved=True, decided_by="ops.director"))
    assert done.data["outcome"]["status"] == "failed"
    assert "DC-TX now has 30 units on hand" in done.data["outcome"]["reason"]
    assert stock(runtime, "DC-TX")["on_hand"] == 30  # never negative
    assert stock(runtime, "DC-AZ")["on_order"] == 300
    assert runtime.db[C.SHIPMENTS].count_documents({"type": "transfer"}) == 0
    approval = runtime.approvals.get(turn.approval["approval_id"])
    assert approval["status"] == "failed" and "30 units" in approval["result"]["reason"]


def test_late_approval_cannot_activate_a_rejected_rule(runtime):
    from supply_chain_agent import services

    rule = runtime.procedures.propose("reorder", "Prefer SUP-STER for MED-0084 at DC-TX.", source="extractor")
    approval_id = rule["approval_id"]
    stale = runtime.approvals.get(approval_id)  # a second request read the approval while it was pending
    services.decide_approval(runtime, approval_id, ApprovalDecision(approved=False, decided_by="alice"))

    real_get = runtime.approvals.get
    calls = iter([stale])
    runtime.approvals.get = lambda aid: next(calls, None) or real_get(aid)
    with pytest.raises(services.ConflictError, match="already rejected"):
        services.decide_approval(runtime, approval_id, ApprovalDecision(approved=True, decided_by="bob"))
    runtime.approvals.get = real_get
    assert runtime.procedures.get(rule["rule_id"])["status"] == "rejected"
    stored = runtime.approvals.get(approval_id)
    assert stored["status"] == "rejected" and stored["decided_by"] == "alice"
