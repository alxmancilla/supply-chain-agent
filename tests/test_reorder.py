import threading
import time
from datetime import timedelta

import pytest

from supply_chain_agent.agents.reorder import service
from supply_chain_agent.agents.reorder.alerts import insert_alert
from supply_chain_agent.agents.reorder.extractor import extract_procedures
from supply_chain_agent.agents.reorder.graph import apply_purchase_order, thread_for
from supply_chain_agent.agents.reorder.tools import (
    assess,
    compute_order_decision,
    consumption_trend,
    supplier_offers,
    validate_recommendation,
)
from supply_chain_agent.agents.reorder.worker import run_worker
from supply_chain_agent.core.approvals import ApprovalDecision
from supply_chain_agent.core.db import C
from supply_chain_agent.core.llm import LLM
from supply_chain_agent.core.time import utcnow
from tests.fakes import ScriptedChat

MED = "ALERT-MED-3017-DC-TX-seed"
LAB = "ALERT-LAB-0331-DC-TX-seed"


def rec(supplier_id="SUP-STER", quantity=1080, unit_price=5.6, confidence="high", **kw):
    return {"supplier_id": supplier_id, "quantity": quantity, "unit_price": unit_price, "expedite": False,
            "confidence": confidence, "rationale": "Best fill rate and lead time.", "applied_rule_ids": [],
            "source_ids": [supplier_id], **kw}


@pytest.fixture
def use(runtime):
    def _use(answer):
        chat = ScriptedChat(answer if callable(answer) else (lambda s, u: answer))
        runtime.set_llm(LLM(chat, runtime.breaker))
        return chat
    return _use


def inv(runtime, product_id="MED-3017", dc_id="DC-TX"):
    return runtime.db[C.INVENTORY].find_one({"product_id": product_id, "dc_id": dc_id})


def alert(runtime, alert_id):
    return runtime.db[C.REORDER_ALERTS].find_one({"alert_id": alert_id})


def offers_ctx(runtime, product_id, category, gap):
    return {"offers": supplier_offers(runtime.db, runtime.realm_id, product_id, category), "category": category,
            "coverage_gap": gap}


# ---------------------------------------------------------------- pure functions

def test_assess_coverage_gap():
    a = assess({"on_hand": 420, "on_order": 0, "reorder_point": 1500, "safety_stock": 600, "daily_use": 210})
    assert a["coverage_gap"] == 1080 and a["recommended_min"] == 1680 and a["expedite"] is False
    a = assess({"on_hand": 30, "on_order": 1500, "reorder_point": 1500, "safety_stock": 600, "daily_use": 210})
    assert a["coverage_gap"] == 0 and a["expedite"] is True


def test_validate_recommendation(runtime):
    lab = offers_ctx(runtime, "LAB-0331", "laboratory", 85)
    assert validate_recommendation(rec("SUP-CLAR", 100, 142.0), lab) == []
    errors = validate_recommendation(rec("SUP-QTG", 100, 99.0), lab)
    assert any("FDA" in e for e in errors)
    assert "no offer" in validate_recommendation(rec("SUP-NOPE", 100, 1.0), lab)[0]
    assert any("minimum order quantity" in e for e in validate_recommendation(rec("SUP-CLAR", 10, 142.0),
                                                                              offers_ctx(runtime, "LAB-0331",
                                                                                         "laboratory", 5)))
    assert any("coverage gap" in e for e in validate_recommendation(rec("SUP-CLAR", 50, 142.0), lab))
    assert any("unit_price" in e for e in validate_recommendation(rec("SUP-CLAR", 100, 120.0), lab))
    assert validate_recommendation(rec("SUP-CLAR", 100, 145.0), lab) == []  # within 5 %
    assert any("sanity" in e for e in validate_recommendation(rec("SUP-CLAR", 5000, 142.0), lab))
    med = offers_ctx(runtime, "MED-3017", "medical_surgical", 1080)
    assert validate_recommendation(rec("SUP-VALU", 1080, 4.4), med) == []  # non-FDA allowed for med-surg


def order(total=4000.0, unit_price=5.6, confidence="high", supplier_id="SUP-STER"):
    return {"supplier_id": supplier_id, "total_cost": total, "unit_price": unit_price, "confidence": confidence}


def test_compute_order_decision_uses_facts_not_confidence(settings):
    known = {"SUP-STER": {"po_count": 1, "last_unit_price": 5.6}}

    def decide(o, history=known, degraded=()):
        return compute_order_decision(o, settings, history=history, degraded=list(degraded))

    for confidence in ("low", "medium", "high"):
        assert decide(order(confidence=confidence))["auto_approve"] is True
    over = decide(order(total=6000))
    assert over["auto_approve"] is False and "over budget" in over["review_reason"]
    new = decide(order(supplier_id="SUP-VALU"))
    assert new["auto_approve"] is False and "no previous order" in new["review_reason"]
    pricier = decide(order(unit_price=6.2))
    assert pricier["auto_approve"] is False and "price up 11%" in pricier["review_reason"]
    assert "supplier history unavailable" in decide(order(), history=None)["review_reason"]
    blind = decide(order(), degraded=["gather_context:procedures:RuntimeError", "validation_failed:attempt_1"])
    assert blind["auto_approve"] is False and blind["review_reason"] == "context unavailable: procedures"


def test_consumption_trend_detects_rising_demand(runtime):
    trend = consumption_trend(runtime.db, runtime.realm_id, "MED-3017", "DC-TX")
    assert trend["trend"] == "rising" and trend["pct_change"] > 10
    assert consumption_trend(runtime.db, runtime.realm_id, "NDC-2201", "DC-OH")["trend"] == "stable"


# ---------------------------------------------------------------- graph runs

def test_auto_approved_order_creates_po_once(runtime, use):
    runtime.settings.reorder_auto_approve_max_usd = 7000
    chat = use(rec())
    before = inv(runtime)["on_order"]
    turn = service.process_alert(runtime, MED, "w1")
    assert turn.status == "completed", turn.answer
    assert turn.data["outcome"]["status"] == "processed"
    po = runtime.db[C.PURCHASE_ORDERS].find_one({"alert_id": MED})
    assert po["supplier_id"] == "SUP-STER" and po["quantity"] == 1080 and po["total_cost"] == 6048.0
    assert po["status"] == "approved" and po["source"] == "reorder_agent"
    assert po["context_manifest"]["nodes"][:3] == ["assess_alert", "gather_context", "draft_recommendation"]
    assert po["context_manifest"]["budget"]["budget"] == runtime.settings.context_token_budget
    assert inv(runtime)["on_order"] == before + 1080
    a = alert(runtime, MED)
    assert a["status"] == "processed" and a["po_id"] == po["po_id"]
    assert runtime.approvals.get(po["approval_id"])["status"] == "executed"
    assert runtime.db[C.MEMORIES].count_documents({"agent_id": "reorder", "kind": "short_term",
                                                   "metadata.product_id": "MED-3017"}) == 1
    assert runtime.db[C.MEMORIES].count_documents({"agent_id": "reorder", "kind": "episodic",
                                                   "metadata.outcome": "approved"}) == 1
    assert len(chat.calls) == 1
    user = chat.calls[0][1]
    assert "SUP-STER" in user and "<memory>" in user and "rising" in user


def test_large_order_waits_for_approval_then_creates_po(runtime, use):
    use(rec(quantity=1680))
    turn = service.process_alert(runtime, MED, "w1")
    assert turn.status == "awaiting_approval"
    assert turn.approval["kind"] == "purchase_order" and turn.approval["amount_usd"] == 9408.0
    assert "over budget" in turn.data["decision"]["review_reason"]
    assert alert(runtime, MED)["status"] == "awaiting_approval"
    assert runtime.db[C.PURCHASE_ORDERS].count_documents({"alert_id": MED}) == 0

    done = service.resume(runtime, turn.thread_id, ApprovalDecision(approved=True, decided_by="procurement"))
    assert done.status == "completed" and done.data["outcome"]["status"] == "processed"
    po = runtime.db[C.PURCHASE_ORDERS].find_one({"alert_id": MED})
    assert po["quantity"] == 1680 and po["approved_by"] == "procurement"
    assert inv(runtime)["on_order"] == 1680
    assert alert(runtime, MED)["status"] == "processed"
    with pytest.raises(LookupError):
        service.resume(runtime, turn.thread_id, ApprovalDecision(approved=True))


def test_rejection_requeues_alert_and_then_escalates(runtime, use):
    runtime.settings.reorder_max_rejections = 2
    use(rec(quantity=1680))
    turn = service.process_alert(runtime, MED, "w1")
    done = service.resume(runtime, turn.thread_id, ApprovalDecision(approved=False, decided_by="proc", note="too much"))
    assert done.data["outcome"]["status"] == "requeued"
    a = alert(runtime, MED)
    assert a["status"] == "pending" and a["rejection_count"] == 1
    assert runtime.db[C.PURCHASE_ORDERS].count_documents({"alert_id": MED}) == 0
    assert inv(runtime)["on_order"] == 0
    recent = runtime.memory.recent_short_term("reorder", {"product_id": "MED-3017", "dc_id": "DC-TX"})
    assert recent and recent[0]["metadata"]["decision"] == "rejected"

    # Second run on the same thread: a new approval id, the rejection is visible to the model.
    chat = use(rec(quantity=1680))
    turn2 = service.process_alert(runtime, MED, "w1")
    assert turn2.status == "awaiting_approval"
    assert turn2.approval["approval_id"] != turn.approval["approval_id"]
    assert "Rejected by proc" in chat.calls[0][1]
    service.resume(runtime, turn2.thread_id, ApprovalDecision(approved=False, decided_by="proc"))
    a = alert(runtime, MED)
    assert a["status"] == "escalated" and a["rejection_count"] == 2


def test_invalid_recommendations_escalate_after_three_attempts(runtime, use):
    chat = use(rec("SUP-QTG", 100, 99.0))
    turn = service.process_alert(runtime, LAB, "w1")
    assert turn.status == "completed"
    assert turn.data["outcome"]["status"] == "escalated"
    assert len(chat.calls) == 3
    assert "failed validation" in chat.calls[1][1] and "FDA" in chat.calls[1][1]
    assert alert(runtime, LAB)["status"] == "escalated"
    assert runtime.db[C.PURCHASE_ORDERS].count_documents({"alert_id": LAB}) == 0


def test_retry_with_feedback_recovers(runtime, use):
    def answer(system, user):
        return rec("SUP-CLAR", 100, 142.0) if "failed validation" in user else rec("SUP-QTG", 100, 99.0)
    chat = use(answer)
    turn = service.process_alert(runtime, LAB, "w1")
    assert turn.status == "awaiting_approval"  # $14,200 is over the auto-approve threshold
    assert turn.data["order"]["supplier_id"] == "SUP-CLAR" and len(chat.calls) == 2
    assert "Prefer Clarity Diagnostics" in chat.calls[0][1]  # active procedure injected


def test_covered_alert_finishes_without_llm(runtime, use):
    chat = use(rec())
    runtime.db[C.INVENTORY].update_one({"product_id": "MED-3017", "dc_id": "DC-TX"}, {"$set": {"on_order": 2000}})
    turn = service.process_alert(runtime, MED, "w1")
    assert turn.data["outcome"]["status"] == "covered"
    assert alert(runtime, MED)["status"] == "processed" and chat.calls == []


def test_apply_purchase_order_is_idempotent(runtime):
    a = alert(runtime, MED)
    order = {"supplier_id": "SUP-STER", "supplier_name": "Sterion Medical", "quantity": 1200, "unit_price": 5.6,
             "total_cost": 6720.0, "lead_time_days": 3}
    approval = {"approval_id": "apr-x", "decided_by": "procurement", "status": "approved"}
    first = apply_purchase_order(runtime, a, order, approval, {})
    second = apply_purchase_order(runtime, a, order, approval, {})
    assert first["created"] is True and second["created"] is False
    assert first["po"]["po_id"] == second["po"]["po_id"]
    assert inv(runtime)["on_order"] == 1200
    assert runtime.db[C.PURCHASE_ORDERS].count_documents({"alert_id": MED}) == 1
    assert len([e for e in alert(runtime, MED)["events"] if e["status"] == "processed"]) == 1


def test_atomic_claim_prevents_double_processing(runtime, use):
    assert service.claim_alert(runtime, MED, "w1") is not None
    assert service.claim_alert(runtime, MED, "w2") is None
    chat = use(rec())
    turn = service.process_alert(runtime, MED, "w2")
    assert turn.status == "failed" and "not claimable" in turn.answer
    assert chat.calls == []


def test_open_circuit_routes_to_human_review(runtime, use):
    runtime.db[C.AGENT_STATE].update_one({"_id": f"llm_circuit:{runtime.realm_id}"},
                                         {"$set": {"opened_until": utcnow() + timedelta(minutes=5)}}, upsert=True)
    turn = service.process_alert(runtime, MED, "w1")
    assert turn.status == "failed" and alert(runtime, MED)["status"] == "human_review"
    assert service.requeue_alert(runtime, MED)["status"] == "pending"


def test_errors_requeue_then_escalate(runtime, use):
    def boom(system, user):
        raise ConnectionError("gateway down")
    use(boom)
    runtime.settings.llm_circuit_failure_threshold = 100
    for expected in ("pending", "pending", "escalated"):
        turn = service.process_alert(runtime, MED, "w1")
        assert turn.status == "failed"
        assert alert(runtime, MED)["status"] == expected
    assert alert(runtime, MED)["error_count"] == 3


def test_recover_stale_and_views(runtime):
    service.claim_alert(runtime, MED, "w1")
    runtime.db[C.REORDER_ALERTS].update_one({"alert_id": MED},
                                            {"$set": {"claimed_at": utcnow() - timedelta(minutes=30)}})
    assert service.recover_stale(runtime) == 1
    assert alert(runtime, MED)["status"] == "pending"
    rows = {(r["product_id"], r["dc_id"]): r for r in service.inventory_view(runtime)}
    assert rows[("MED-3017", "DC-TX")]["below_rop"] is True and rows[("MED-3017", "DC-TX")]["days_of_stock"] == 2.0
    assert rows[("NDC-2201", "DC-OH")]["below_rop"] is False
    assert len(service.list_alerts(runtime, "pending")) == 2
    assert len(service.list_purchase_orders(runtime, "in_transit")) == 3


def test_insert_alert_dedups_and_dead_letters(runtime):
    low = inv(runtime, "NDC-1043", "DC-TX") | {"on_hand": 100}
    created = insert_alert(runtime.db, runtime.settings, low, "test")
    assert created and created["status"] == "pending" and created["days_of_stock"] == 3.3
    assert insert_alert(runtime.db, runtime.settings, low, "test") is None  # active alert exists
    assert insert_alert(runtime.db, runtime.settings, {"product_id": "X", "dc_id": "DC-TX", "on_hand": -1}, "t") is None
    assert runtime.db[C.DEAD_LETTERS].count_documents({"type": "alert"}) == 1


# ---------------------------------------------------------------- extractor and worker

def test_extractor_proposes_rule_that_needs_approval(runtime):
    now = utcnow()
    for i, pid in enumerate(["MED-3017", "MED-3110", "MED-0084", "MED-3017", "MED-3110"]):
        runtime.db[C.PURCHASE_ORDERS].insert_one({
            "realm_id": runtime.realm_id, "po_id": f"PO-T-{i}", "product_id": pid, "dc_id": "DC-TX",
            "supplier_id": "SUP-STER", "quantity": 500, "unit_price": 5.0, "total_cost": 2500.0,
            "status": "received" if i % 2 else "approved", "created_at": now - timedelta(days=i)})
    proposals = extract_procedures(runtime, min_evidence=5)
    assert len(proposals) == 1
    rule = proposals[0]
    assert rule["rule"] == "Prefer Sterion Medical (SUP-STER) for medical_surgical products at DC-TX"
    assert rule["status"] == "proposed" and rule["source"] == "extractor"
    assert rule["evidence"]["po_count"] == 5
    assert runtime.approvals.get(rule["approval_id"])["status"] == "pending"
    assert all(r["rule_id"] != rule["rule_id"] for r in runtime.procedures.list_rules("reorder"))  # not active
    assert extract_procedures(runtime, min_evidence=6) == []


def test_worker_polling_fallback_processes_pending_alerts(runtime, use):
    def answer(system, user):
        # Match the alert JSON, not memories (the seeded LAB-0331 episode is recalled for MED-3017 too).
        return rec("SUP-CLAR", 100, 142.0) if '"product_id":"LAB-0331"' in user else rec(quantity=1680)
    use(answer)
    stop = threading.Event()
    thread = threading.Thread(target=run_worker, args=(runtime, stop), kwargs={"poll_seconds": 0.05}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if runtime.db[C.REORDER_ALERTS].count_documents({"status": "awaiting_approval"}) == 2:
            break
        time.sleep(0.05)
    stop.set()
    thread.join(10)
    assert not thread.is_alive()
    assert runtime.db[C.REORDER_ALERTS].count_documents({"status": "awaiting_approval"}) == 2
    assert runtime.graph("reorder", None).get_state({"configurable": {"thread_id": thread_for(LAB)}}).next


# ---------------------------------------------------------------- review fixes: decide from facts, re-check, expiry

def test_model_confidence_does_not_change_who_approves(runtime, use):
    runtime.settings.reorder_auto_approve_max_usd = 20000
    use(rec(confidence="medium"))
    turn = service.process_alert(runtime, MED, "w1")  # known supplier, stable price, under the limit
    assert turn.data["outcome"]["status"] == "processed"
    assert runtime.approvals.get(turn.data["approval"]["approval_id"])["decided_by"] == "policy"

    use(rec("SUP-CLAR", 100, 142.0, confidence="high"))
    turn = service.process_alert(runtime, LAB, "w1")  # $14,200, first order from this supplier
    assert turn.status == "awaiting_approval"
    assert "no previous order of this product from SUP-CLAR" in turn.data["decision"]["review_reason"]


def test_missing_rules_send_the_order_to_a_person(runtime, use):
    runtime.settings.reorder_auto_approve_max_usd = 7000
    use(rec())

    def down(*args, **kwargs):
        raise RuntimeError("search down")

    runtime.procedures._search = down
    runtime.memory._search = down
    turn = service.process_alert(runtime, MED, "w1")
    assert turn.status == "awaiting_approval"
    reason = turn.data["decision"]["review_reason"]
    assert "context unavailable" in reason and "procedures" in reason and "semantic_memory" in reason
    assert runtime.db[C.PURCHASE_ORDERS].count_documents({"alert_id": MED}) == 0


def wait_for_lab_approval(runtime, use):
    use(rec("SUP-CLAR", 100, 142.0))
    turn = service.process_alert(runtime, LAB, "w1")
    assert turn.status == "awaiting_approval"
    return turn


def test_approved_order_is_not_placed_when_stock_arrived_meanwhile(runtime, use):
    turn = wait_for_lab_approval(runtime, use)
    runtime.db[C.INVENTORY].update_one({"product_id": "LAB-0331", "dc_id": "DC-TX"}, {"$inc": {"on_hand": 5000}})
    done = service.resume(runtime, turn.thread_id, ApprovalDecision(approved=True, decided_by="procurement"))
    assert done.data["outcome"]["status"] == "covered"
    assert runtime.db[C.PURCHASE_ORDERS].count_documents({"alert_id": LAB}) == 0
    assert inv(runtime, "LAB-0331")["on_order"] == 0
    assert alert(runtime, LAB)["status"] == "processed" and alert(runtime, LAB)["resolution"] == "covered"
    approval = runtime.approvals.get(turn.approval["approval_id"])
    assert approval["status"] == "failed" and "covered" in approval["result"]["reason"]
    assert runtime.db[C.MEMORIES].count_documents({"agent_id": "reorder", "metadata.product_id": "LAB-0331",
                                                   "kind": "short_term"}) == 0


def test_approved_order_is_sent_back_when_supplier_or_price_changed(runtime, use):
    turn = wait_for_lab_approval(runtime, use)
    runtime.db[C.SUPPLIERS].update_one({"supplier_id": "SUP-CLAR"}, {"$set": {"fda_registered": False}})
    runtime.db[C.SUPPLIERS].update_one({"supplier_id": "SUP-CLAR", "offers.product_id": "LAB-0331"},
                                       {"$set": {"offers.$.unit_price": 170.0}})
    done = service.resume(runtime, turn.thread_id, ApprovalDecision(approved=True, decided_by="procurement"))
    assert done.data["outcome"]["status"] == "superseded"
    note = done.data["outcome"]["note"]
    assert "no longer FDA registered" in note and "price changed from $142.00 to $170.00" in note
    assert runtime.db[C.PURCHASE_ORDERS].count_documents({"alert_id": LAB}) == 0
    assert alert(runtime, LAB)["status"] == "pending"  # runs again on fresh data
    assert runtime.approvals.get(turn.approval["approval_id"])["status"] == "failed"


def test_expired_approval_releases_the_alert(runtime, use):
    from supply_chain_agent import services

    turn = wait_for_lab_approval(runtime, use)
    approval_id = turn.approval["approval_id"]
    assert runtime.approvals.get(approval_id)["expires_at"] > utcnow() + timedelta(days=6)
    runtime.db[C.APPROVALS].update_one({"approval_id": approval_id},
                                       {"$set": {"expires_at": utcnow() - timedelta(minutes=1)}})
    assert services.expire_overdue_approvals(runtime) == 1
    assert runtime.approvals.get(approval_id)["status"] == "expired"
    assert alert(runtime, LAB)["status"] == "escalated"
    assert insert_alert(runtime.db, runtime.settings, inv(runtime, "LAB-0331"), "test") is not None
    with pytest.raises(services.ConflictError):
        services.decide_approval(runtime, approval_id, ApprovalDecision(approved=True))


def test_approval_whose_saved_progress_is_gone_expires(runtime, use):
    from supply_chain_agent import services

    turn = wait_for_lab_approval(runtime, use)
    runtime.checkpointer.delete_thread(turn.thread_id)  # what the 14-day checkpoint TTL does
    with pytest.raises(services.ConflictError, match="expired"):
        services.decide_approval(runtime, turn.approval["approval_id"], ApprovalDecision(approved=True))
    assert runtime.approvals.get(turn.approval["approval_id"])["status"] == "expired"
    assert alert(runtime, LAB)["status"] == "escalated"


def test_requeued_alert_gets_a_fresh_approval(runtime, use):
    from supply_chain_agent import services

    turn = wait_for_lab_approval(runtime, use)
    runtime.checkpointer.delete_thread(turn.thread_id)
    with pytest.raises(services.ConflictError):
        services.decide_approval(runtime, turn.approval["approval_id"], ApprovalDecision(approved=True))
    service.requeue_alert(runtime, LAB)
    again = service.process_alert(runtime, LAB, "w1")
    assert again.status == "awaiting_approval"
    assert again.approval["approval_id"] != turn.approval["approval_id"]
    assert services.decide_approval(runtime, again.approval["approval_id"],
                                    ApprovalDecision(approved=True, decided_by="procurement"))["turn"]["status"] \
        == "completed"
    assert runtime.db[C.PURCHASE_ORDERS].count_documents({"alert_id": LAB}) == 1


def test_crash_after_the_decision_is_finished_by_maintenance(runtime, use):
    from supply_chain_agent import services

    turn = wait_for_lab_approval(runtime, use)
    approval_id = turn.approval["approval_id"]
    # The decision was stored, then the process died before the graph continued.
    runtime.approvals.record_decision(approval_id, ApprovalDecision(approved=True, decided_by="procurement"))
    with pytest.raises(services.ConflictError, match="already approved"):
        services.decide_approval(runtime, approval_id, ApprovalDecision(approved=True))
    assert services.finish_decided_approvals(runtime) == 0  # still inside the grace period
    runtime.db[C.APPROVALS].update_one({"approval_id": approval_id},
                                       {"$set": {"decided_at": utcnow() - timedelta(minutes=10)}})
    assert services.finish_decided_approvals(runtime) == 1
    po = runtime.db[C.PURCHASE_ORDERS].find_one({"alert_id": LAB})
    assert po["approved_by"] == "procurement" and inv(runtime, "LAB-0331")["on_order"] == 100
    approval = runtime.approvals.get(approval_id)
    assert approval["status"] == "executed" and approval["thread_closed"] is True
    assert services.finish_decided_approvals(runtime) == 0


def test_finisher_never_resumes_a_thread_paused_on_another_approval(runtime, use):
    from supply_chain_agent import services

    turn = wait_for_lab_approval(runtime, use)
    runtime.db[C.APPROVALS].insert_one({
        "realm_id": runtime.realm_id, "approval_id": "apr-old", "agent_id": "reorder", "status": "approved",
        "decided_by": "someone", "thread_id": turn.thread_id, "decided_at": utcnow() - timedelta(hours=1)})
    assert services.finish_decided_approvals(runtime) == 0
    assert runtime.db[C.APPROVALS].find_one({"approval_id": "apr-old"})["thread_closed"] is True
    assert runtime.approvals.get(turn.approval["approval_id"])["status"] == "pending"
    assert runtime.db[C.PURCHASE_ORDERS].count_documents({"alert_id": LAB}) == 0


def test_rule_reward_and_memory_are_written_once_per_key(runtime):
    rule = runtime.procedures.list_rules("reorder")[0]
    before = float(rule.get("weight", 0))
    assert runtime.procedures.reward([rule["rule_id"]], 0.5, key="apr-1") == 1
    assert runtime.procedures.reward([rule["rule_id"]], 0.5, key="apr-1") == 0
    assert runtime.procedures.get(rule["rule_id"])["weight"] == before + 0.5
    first = runtime.memory.remember("reorder", "episodic", "Ordered 100 units.", key="apr-1")
    second = runtime.memory.remember("reorder", "episodic", "Ordered 100 units.", key="apr-1")
    assert first["memory_id"] == second["memory_id"] and second["status"] == "exists"
    assert runtime.db[C.MEMORIES].count_documents({"memory_id": first["memory_id"]}) == 1
