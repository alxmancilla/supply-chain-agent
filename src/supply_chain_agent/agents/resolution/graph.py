"""Shipment resolution copilot.

START → classify → (fan-out) retrieve_* → reflect ─(no evidence, once)→ retrieve_knowledge
                                              └→ respond → plan_action → approve ⏸ → execute → save_memory → END
                                                     └──────────────(not actionable / no action)──→ save_memory
"""

import json
from typing import Annotated, Any, TypedDict
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import interrupt

from supply_chain_agent.agents.base import thread_id_of
from supply_chain_agent.agents.resolution import tools
from supply_chain_agent.agents.resolution.intents import (
    ACTIONABLE,
    BRANCHES,
    extract_entities,
    heuristic_intent,
)
from supply_chain_agent.agents.resolution.schemas import ActionProposal, EvidenceReflection, IntentDecision
from supply_chain_agent.core.approvals import ApprovalDecision, ApprovalRequest, approval_id_for
from supply_chain_agent.core.bootstrap import KNOWLEDGE_TEXT_INDEX, KNOWLEDGE_VECTOR_INDEX
from supply_chain_agent.core.context import Section, build_manifest, fit_sections
from supply_chain_agent.core.db import C, run_transaction
from supply_chain_agent.core.graphing import RESET, add_usage, extend_list, merge_dict, node, turn_reset
from supply_chain_agent.core.procedures import format_rules
from supply_chain_agent.core.prompts import load_prompt, render, system_prompt, untrusted
from supply_chain_agent.core.retrieval import SearchSpec
from supply_chain_agent.core.runtime import Runtime
from supply_chain_agent.core.time import event, utcnow
from supply_chain_agent.domain import carriers as carrier_graph
from supply_chain_agent.domain.model import AGENT_RESOLUTION

AGENT_ID = AGENT_RESOLUTION
KNOWLEDGE_SPEC = SearchSpec(KNOWLEDGE_VECTOR_INDEX, "text", KNOWLEDGE_TEXT_INDEX, ("doc_id", "doc_type", "title"))
STATE_CHANGING = {"expedite", "carrier_switch", "reallocation", "standing_rule"}


class ActionNoLongerValid(RuntimeError):
    """An approved action no longer fits current data (e.g. stock moved while it waited)."""


class ResolutionState(TypedDict, total=False):
    messages: Annotated[list, add_messages]
    turn_id: str
    question: str
    intent: str
    branches: list[str]
    entities: dict[str, Any]
    evidence: Annotated[dict[str, Any], merge_dict]
    followup_query: str
    replans: int
    answer: str
    citations: list[str]
    manifest: dict[str, Any]
    proposal: dict[str, Any] | None
    approval: dict[str, Any] | None
    outcome: dict[str, Any] | None
    degraded: Annotated[list[str], extend_list]
    latency_ms: Annotated[dict[str, float], merge_dict]
    usage: Annotated[dict[str, int], add_usage]


def turn_input(question: str) -> dict[str, Any]:
    """Fresh per-turn state. Conversation history (messages) is the only thing carried across turns."""
    return {
        "messages": [HumanMessage(question)],
        "turn_id": uuid4().hex[:12],
        "question": question,
        "intent": "",
        "branches": [],
        "entities": {},
        "evidence": RESET,
        "followup_query": "",
        "replans": 0,
        "answer": "",
        "citations": [],
        "manifest": {},
        "proposal": None,
        "approval": None,
        "outcome": None,
        **turn_reset(),
    }


def source_ids(evidence: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    for hit in evidence.get("knowledge", []):
        ids.add(hit.get("doc_id", ""))
    for rule in evidence.get("procedures", []):
        ids.add(rule.get("rule_id", ""))
    for mem in evidence.get("memories", []) + evidence.get("episodes", []):
        ids.add(mem.get("memory_id", ""))
    snap = evidence.get("snapshot") or {}
    if snap.get("shipment"):
        ids.add(snap["shipment"]["shipment_id"])
    for opt in evidence.get("carriers", {}).get("options", []):
        ids.add(opt.get("source_doc", ""))
    return {i for i in ids if i}


def build_graph(runtime: Runtime) -> Any:
    db, settings = runtime.db, runtime.settings
    realm = settings.realm_id

    @node("classify")
    def classify(state: ResolutionState) -> dict[str, Any]:
        question = state["question"]
        entities = extract_entities(question)
        intent = heuristic_intent(question)
        update: dict[str, Any] = {}
        if intent is None:
            try:
                result = runtime.get_llm().structured(
                    "Classify a healthcare distribution planner message. Intents: shipment (exception on an "
                    "inbound shipment), carrier (carrier/lane questions), policy (SOPs, contracts), rule (asks "
                    "for a durable rule), memory (preferences or past incidents), general.",
                    untrusted("user_message", question),
                    IntentDecision,
                )
                intent, update["usage"] = result.value.intent, result.usage
            except Exception as exc:
                intent = "general"
                update["degraded"] = [f"classify:llm_fallback:{exc.__class__.__name__}"]
        if entities.get("shipment_id") or entities.get("product_id"):
            snap = tools.shipment_snapshot(db, realm, entities.get("shipment_id"), entities.get("product_id"))
            shipment = snap.get("shipment") or {}
            product = snap.get("product") or {}
            entities.setdefault("lane_id", shipment.get("lane_id"))
            entities.setdefault("weight_lb", shipment.get("weight_lb"))
            if product.get("cold_chain"):
                entities["cold_chain"] = True
            entities["product_id"] = product.get("product_id") or entities.get("product_id")
        return {**update, "intent": intent, "branches": list(BRANCHES[intent]),
                "entities": {k: v for k, v in entities.items() if v is not None}}

    def fan_out(state: ResolutionState) -> list[str]:
        return [f"retrieve_{b}" for b in state["branches"]]

    @node("retrieve_snapshot", isolate=True)
    def retrieve_snapshot(state: ResolutionState) -> dict[str, Any]:
        e = state["entities"]
        return {"evidence": {"snapshot": tools.shipment_snapshot(db, realm, e.get("shipment_id"), e.get("product_id"))}}

    @node("retrieve_knowledge", isolate=True)
    def retrieve_knowledge(state: ResolutionState) -> dict[str, Any]:
        query = state.get("followup_query") or state["question"]
        result = runtime.search(db[C.KNOWLEDGE], KNOWLEDGE_SPEC, query, settings, {"realm_id": realm}, 5)
        previous = state.get("evidence", {}).get("knowledge", []) if state.get("followup_query") else []
        update: dict[str, Any] = {
            "evidence": {"knowledge": previous + result.hits, "knowledge_variant": result.variant}}
        if result.variant != "hybrid+rerank":
            update["degraded"] = [f"retrieve_knowledge:variant={result.variant}"]
        return update

    @node("retrieve_memories", isolate=True)
    def retrieve_memories(state: ResolutionState) -> dict[str, Any]:
        hits = runtime.memory.recall(AGENT_ID, "semantic", state["question"], 3, user_id=settings.user_id)
        return {"evidence": {"memories": hits}}

    @node("retrieve_episodes", isolate=True)
    def retrieve_episodes(state: ResolutionState) -> dict[str, Any]:
        hits = runtime.memory.recall(AGENT_ID, "episodic", state["question"], 3, user_id=settings.user_id)
        return {"evidence": {"episodes": hits}}

    @node("retrieve_procedures", isolate=True)
    def retrieve_procedures(state: ResolutionState) -> dict[str, Any]:
        return {"evidence": {"procedures": runtime.procedures.retrieve(AGENT_ID, state["question"], 3)}}

    @node("retrieve_carriers", isolate=True)
    def retrieve_carriers(state: ResolutionState) -> dict[str, Any]:
        e = state["entities"]
        lane = e.get("lane_id")
        if not lane:
            return {"evidence": {"carriers": {"options": [], "note": "no lane identified"}}}
        weight = e.get("weight_lb")
        options = carrier_graph.carrier_options(db, realm, lane, weight_lb=weight,
                                                cold_chain=bool(e.get("cold_chain")))
        for opt in options:
            if weight:
                opt["estimated_cost_usd"] = carrier_graph.estimate_cost(opt, weight)
        result: dict[str, Any] = {"lane_id": lane, "cold_chain_required": bool(e.get("cold_chain")),
                                  "options": options}
        if not options and "-" in lane:
            origin, dest = lane.split("-", 1)
            result["alternative_routes"] = carrier_graph.routes(db, realm, origin, dest)
        return {"evidence": {"carriers": result}}

    @node("reflect")
    def reflect(state: ResolutionState) -> dict[str, Any]:
        ev = state.get("evidence", {})
        has_evidence = any(ev.get(k) for k in ("knowledge", "procedures", "memories", "episodes")) or bool(
            (ev.get("snapshot") or {}).get("shipment") or ev.get("carriers", {}).get("options"))
        if has_evidence or state.get("replans", 0) >= 1:
            return {"followup_query": ""}
        try:
            result = runtime.get_llm().structured(
                "No evidence was found for the planner question. Suggest one alternative search query for "
                "SOPs, contracts, route guides or policies that would answer it.",
                untrusted("user_message", state["question"]),
                EvidenceReflection,
            )
        except Exception as exc:
            return {"replans": 1, "degraded": [f"reflect:{exc.__class__.__name__}", "evidence_insufficient"]}
        if result.value.sufficient or not result.value.followup_query:
            return {"replans": 1, "usage": result.usage, "degraded": ["evidence_insufficient"]}
        return {"replans": 1, "followup_query": result.value.followup_query, "usage": result.usage}

    def after_reflect(state: ResolutionState) -> str:
        return "retrieve_knowledge" if state.get("followup_query") else "respond"

    def context_block(state: ResolutionState) -> tuple[str, Any]:
        ev = state.get("evidence", {})
        snap = ev.get("snapshot") or {}

        def dump(obj: Any) -> str:
            return json.dumps(obj, default=str, separators=(",", ":"))

        sections = [
            Section("snapshot", [dump(snap)] if snap else [], 90),
            Section("procedures", [format_rules(ev.get("procedures", []))] if ev.get("procedures") else [], 80),
            Section("carriers", [dump(o) for o in ev.get("carriers", {}).get("options", [])]
                    + [dump(r) for r in ev.get("carriers", {}).get("alternative_routes", [])], 70),
            Section("knowledge", [f"[{h['doc_id']}] {h['text']}" for h in ev.get("knowledge", [])], 50),
            Section("memories", [f"[{m['memory_id']}] {m['content']}" for m in ev.get("memories", [])], 40),
            Section("episodes", [f"[{m['memory_id']}] {m['content']}" for m in ev.get("episodes", [])], 30),
        ]
        fitted, report = fit_sections(sections, settings.context_token_budget)
        text = "\n\n".join(f"## {name}\n{body}" for name, body in fitted.items() if body)
        return text or "(no context found)", report

    @node("respond")
    def respond(state: ResolutionState) -> dict[str, Any]:
        context, report = context_block(state)
        history = [m for m in state.get("messages", [])[:-1] if isinstance(m, (HumanMessage, AIMessage))][-6:]
        transcript = "\n".join(f"{'Planner' if isinstance(m, HumanMessage) else 'Agent'}: {m.content}"
                               for m in history)
        user = "\n\n".join(p for p in [
            f"Earlier conversation:\n{transcript}" if transcript else "",
            untrusted("context", context),
            untrusted("user_message", state["question"]),
        ] if p)
        result = runtime.get_llm().text(system_prompt("resolution"), user)
        ev = state.get("evidence", {})
        known = source_ids(ev)
        cited = sorted(i for i in known if i in result.value)
        degraded = ["citations_missing"] if known and not cited else []
        manifest = build_manifest(
            sources=[
                {"name": "shipment_snapshot", "count": 1 if (ev.get("snapshot") or {}).get("shipment") else 0},
                {"name": "knowledge_corpus", "count": len(ev.get("knowledge", [])),
                 "variant": ev.get("knowledge_variant")},
                {"name": "procedures", "count": len(ev.get("procedures", []))},
                {"name": "carrier_graph", "count": len(ev.get("carriers", {}).get("options", []))},
                {"name": "semantic_memory", "count": len(ev.get("memories", []))},
                {"name": "episodic_memory", "count": len(ev.get("episodes", []))},
            ],
            budget=report,
            guardrails=["cold-chain carriers only", "approval for state changes", "cite sources"],
            intent=state.get("intent"),
            branches=state.get("branches"),
        )
        return {"answer": result.value, "citations": cited, "manifest": manifest, "usage": result.usage,
                "degraded": degraded, "messages": [AIMessage(result.value)]}

    def after_respond(state: ResolutionState) -> str:
        return "plan_action" if state.get("intent") in ACTIONABLE else "save_memory"

    @node("plan_action", isolate=True)
    def plan_action(state: ResolutionState) -> dict[str, Any]:
        context, _ = context_block(state)
        prompt = render(load_prompt("resolution", "plan"), question=untrusted("user_message", state["question"]),
                        answer=state.get("answer", ""), context=untrusted("context", context))
        result = runtime.get_llm().structured(load_prompt("resolution", "guardrails"), prompt, ActionProposal)
        proposal, blocked = enforce_guardrails(result.value, state)
        update: dict[str, Any] = {"proposal": proposal.model_dump(), "usage": result.usage}
        if blocked:
            update["degraded"] = [f"proposal_blocked:{blocked}"]
        return update

    def enforce_guardrails(p: ActionProposal, state: ResolutionState) -> tuple[ActionProposal, str]:
        ev = state.get("evidence", {})
        options = {o["carrier_id"]: o for o in ev.get("carriers", {}).get("options", [])}
        if p.action in {"expedite", "carrier_switch"}:
            if not p.shipment_id and state["entities"].get("shipment_id"):
                p.shipment_id = state["entities"]["shipment_id"]
            if not p.shipment_id:
                return ActionProposal(rationale="no shipment identified"), "missing_shipment"
            if p.carrier_id not in options:
                return ActionProposal(rationale=f"carrier {p.carrier_id} not a valid option"), "carrier_not_on_lane"
            if p.estimated_cost_usd in (None, 0) and options[p.carrier_id].get("estimated_cost_usd"):
                p.estimated_cost_usd = options[p.carrier_id]["estimated_cost_usd"]
        if p.action == "reallocation":
            transfers = {t["from_dc"]: t for t in (ev.get("snapshot") or {}).get("transfer_options", [])}
            t = transfers.get(p.from_dc or "")
            if not t or not p.quantity or p.quantity > t["available_units"]:
                return ActionProposal(rationale="transfer exceeds available surplus"), "transfer_exceeds_surplus"
            p.to_dc = p.to_dc or t["to_dc"]
            p.product_id = p.product_id or state["entities"].get("product_id")
        if p.action == "standing_rule" and not (p.rule or "").strip():
            return ActionProposal(rationale="empty rule"), "empty_rule"
        return p, ""

    def after_plan(state: ResolutionState) -> str:
        proposal = state.get("proposal") or {}
        return "approve" if proposal.get("action") in STATE_CHANGING else "save_memory"

    @node("approve")
    def approve(state: ResolutionState, config: RunnableConfig) -> dict[str, Any]:
        p = state["proposal"] or {}
        thread_id = thread_id_of(config)
        amount = p.get("estimated_cost_usd")
        kind = "procedure" if p["action"] == "standing_rule" else p["action"]
        title = (f"Standing rule: {p.get('rule')}" if kind == "procedure"
                 else f"{p['action'].replace('_', ' ').title()} {p.get('shipment_id') or p.get('product_id') or ''}")
        req = ApprovalRequest(
            approval_id=approval_id_for(AGENT_ID, thread_id, state["turn_id"], p),
            agent_id=AGENT_ID, kind=kind, title=title.strip(), summary=p.get("rationale", ""),
            amount_usd=amount, thread_id=thread_id, payload=p,
        )
        if kind != "procedure" and amount is not None and amount <= settings.resolution_auto_approve_max_usd:
            decided = runtime.approvals.auto_approve(req, f"≤ ${settings.resolution_auto_approve_max_usd:,.0f}")
            return {"approval": decided}
        runtime.approvals.request(req)
        decision = ApprovalDecision.model_validate(interrupt(req.model_dump()))
        return {"approval": runtime.approvals.record_decision(req.approval_id, decision)}

    @node("execute")
    def execute(state: ResolutionState) -> dict[str, Any]:
        approval = state.get("approval") or {}
        p = state.get("proposal") or {}
        if approval.get("status") not in {"approved", "executed"}:
            note = f"Rejected by {approval.get('decided_by', 'approver')}. No changes were made."
            return {"outcome": {"status": "rejected", "note": approval.get("note", "")},
                    "answer": f"{state.get('answer', '')}\n\n**{note}**", "messages": [AIMessage(note)]}
        try:
            result = apply_action(p, approval)
        except ActionNoLongerValid as exc:
            runtime.approvals.mark_failed(approval["approval_id"], f"not carried out: {exc}")
            note = f"Approved by {approval.get('decided_by')}, but not carried out: {exc}. Ask again for fresh options."
            return {"outcome": {"status": "failed", "reason": str(exc)},
                    "answer": f"{state.get('answer', '')}\n\n**{note}**", "messages": [AIMessage(note)]}
        runtime.approvals.mark_executed(approval["approval_id"], result)
        note = f"Approved by {approval.get('decided_by')}: {result['summary']}"
        return {"outcome": {"status": "executed", **result},
                "answer": f"{state.get('answer', '')}\n\n**{note}**", "messages": [AIMessage(note)]}

    def apply_action(p: dict[str, Any], approval: dict[str, Any]) -> dict[str, Any]:
        action = p["action"]
        actor = approval.get("decided_by", "approver")
        if action in {"expedite", "carrier_switch"}:
            db[C.SHIPMENTS].update_one(
                {"realm_id": realm, "shipment_id": p["shipment_id"]},
                {"$set": {"carrier_id": p["carrier_id"],
                          "status": "expedited" if action == "expedite" else "in_transit",
                          "updated_at": utcnow(), "last_action": {"approval_id": approval["approval_id"], **p}},
                 "$push": {"events": event(action, actor, p.get("rationale", ""))}},
            )
            return {"summary": f"{p['shipment_id']} moved to {p['carrier_id']}", "shipment_id": p["shipment_id"]}
        if action == "reallocation":
            transfer_id = f"SH-TR-{approval['approval_id'][-6:].upper()}"
            qty = int(p["quantity"])
            source = {"realm_id": realm, "product_id": p["product_id"], "dc_id": p["from_dc"]}

            def txn(session: Any) -> None:
                if db[C.SHIPMENTS].find_one({"realm_id": realm, "shipment_id": transfer_id}, {"_id": 1},
                                            session=session):
                    return  # already applied by an earlier attempt
                # Stock may have moved while the approval waited: re-check the surplus now, and guard the
                # decrement itself so stock can never go below zero even without a transaction.
                inv = db[C.INVENTORY].find_one(source, {"_id": 0}, session=session) or {}
                surplus = tools.transfer_surplus(inv)
                if qty > surplus:
                    raise ActionNoLongerValid(f"{p['from_dc']} now has {int(inv.get('on_hand', 0))} units "
                                              f"on hand, a surplus of {max(surplus, 0)}; {qty} requested")
                moved = db[C.INVENTORY].update_one(
                    {**source, "on_hand": {"$gte": qty}},
                    {"$inc": {"on_hand": -qty}, "$set": {"updated_at": utcnow()}}, session=session)
                if moved.matched_count == 0:
                    raise ActionNoLongerValid(f"{p['from_dc']} no longer has {qty} units on hand")
                db[C.INVENTORY].update_one(
                    {"realm_id": realm, "product_id": p["product_id"], "dc_id": p["to_dc"]},
                    {"$inc": {"on_order": p["quantity"]}}, session=session)
                db[C.SHIPMENTS].update_one(
                    {"realm_id": realm, "shipment_id": transfer_id},
                    {"$setOnInsert": {"realm_id": realm, "shipment_id": transfer_id, "type": "transfer",
                                      "product_id": p["product_id"], "from_dc": p["from_dc"], "dc_id": p["to_dc"],
                                      "quantity": p["quantity"], "status": "scheduled", "created_at": utcnow(),
                                      "events": [event("scheduled", actor, p.get("rationale", ""))]}},
                    upsert=True, session=session)

            run_transaction(runtime.client, settings.mongodb_transactions, txn)
            return {"summary": f"transfer {transfer_id}: {p['quantity']} × {p['product_id']} "
                               f"{p['from_dc']} → {p['to_dc']}", "shipment_id": transfer_id}
        if action == "standing_rule":
            rule = runtime.procedures.propose(AGENT_ID, p["rule"], pattern=p.get("pattern") or "",
                                              category=p.get("category") or "general", source="user",
                                              request_approval=False, dedup=False)
            runtime.procedures.set_status(rule["rule_id"], "active", actor)
            return {"summary": f"rule {rule['rule_id']} is now active", "rule_id": rule["rule_id"]}
        raise ValueError(f"unsupported action {action}")

    @node("save_memory", isolate=True)
    def save_memory(state: ResolutionState) -> dict[str, Any]:
        p = state.get("proposal") or {}
        outcome = state.get("outcome") or {}
        if p.get("action") in STATE_CHANGING:
            runtime.memory.remember_safely(
                AGENT_ID, "episodic",
                f"Planner asked: {state['question'][:300]} | Proposed {p['action']} "
                f"({p.get('shipment_id') or p.get('product_id') or p.get('rule') or ''}) | "
                f"Outcome: {outcome.get('status', 'pending')} {outcome.get('summary', '')}".strip(),
                user_id=settings.user_id,
                metadata={"product_id": p.get("product_id"), "outcome": outcome.get("status")},
                key=f"{state.get('turn_id')}:episode",
            )
        if state.get("intent") == "memory" and any(w in state["question"].lower() for w in ("remember", "prefer")):
            runtime.memory.remember_safely(AGENT_ID, "semantic", state["question"], user_id=settings.user_id)
        return {}

    g = StateGraph(ResolutionState)
    retrieve_nodes = {
        "retrieve_snapshot": retrieve_snapshot,
        "retrieve_knowledge": retrieve_knowledge,
        "retrieve_memories": retrieve_memories,
        "retrieve_episodes": retrieve_episodes,
        "retrieve_procedures": retrieve_procedures,
        "retrieve_carriers": retrieve_carriers,
    }
    g.add_node("classify", classify)
    for name, fn in retrieve_nodes.items():
        g.add_node(name, fn)
        g.add_edge(name, "reflect")
    for name, fn in [("reflect", reflect), ("respond", respond), ("plan_action", plan_action),
                     ("approve", approve), ("execute", execute), ("save_memory", save_memory)]:
        g.add_node(name, fn)
    g.add_edge(START, "classify")
    g.add_conditional_edges("classify", fan_out, list(retrieve_nodes))
    g.add_conditional_edges("reflect", after_reflect, ["retrieve_knowledge", "respond"])
    g.add_conditional_edges("respond", after_respond, ["plan_action", "save_memory"])
    g.add_conditional_edges("plan_action", after_plan, ["approve", "save_memory"])
    g.add_edge("approve", "execute")
    g.add_edge("execute", "save_memory")
    g.add_edge("save_memory", END)
    return g.compile(checkpointer=runtime.checkpointer)
