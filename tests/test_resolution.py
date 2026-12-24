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
