"""Healthcare distribution returns and recalls agent.

START → classify → gather_context → triage ─(approve_*)→ disposition → persist → END
                                           ├(reject)────────────────────→ persist
                                           └(escalate_to_human)→ escalate → human_review ⏸
                                                                   ├(approved)→ disposition
                                                                   └(rejected)→ persist
"""

import re
from datetime import timedelta
from typing import Annotated, Any, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from supply_chain_agent.agents.base import thread_id_of
from supply_chain_agent.agents.returns import analytics
from supply_chain_agent.agents.returns.analytics import KNOWLEDGE_SPEC, RETURNS_SPEC
from supply_chain_agent.agents.returns.schemas import (
    APPROVE_DECISIONS,
    QUALITY_CATEGORIES,
    Classification,
    DispositionChoice,
    ReturnRequest,
    Triage,
)
from supply_chain_agent.core.approvals import ApprovalDecision, ApprovalRequest, approval_id_for
from supply_chain_agent.core.context import Section, fit_sections
from supply_chain_agent.core.db import C, run_transaction
from supply_chain_agent.core.graphing import add_usage, extend_list, merge_dict, node, turn_reset
from supply_chain_agent.core.procedures import format_rules
from supply_chain_agent.core.prompts import load_prompt, render, system_prompt, untrusted
from supply_chain_agent.core.runtime import Runtime
from supply_chain_agent.core.time import event, utcnow
from supply_chain_agent.domain.model import AGENT_RETURNS

AGENT_ID = AGENT_RETURNS
FREQUENT_RETURNER_THRESHOLD = 3
FREQUENT_RETURNER_DAYS = 30
CAPA_DEFECT_RATE_PCT = 2.0
CREDIT_NO_RETURN_MAX_UNIT_COST = 25.0
LOW_CONFIDENCE = 0.5

_RECALL = re.compile(r"\brecall(s|ed)?\b", re.IGNORECASE)
_CONTROLLED = re.compile(
    r"\b(controlled substance|schedule (ii|iii|iv|v|2|3|4|5)|c-?ii|dea\b|opioid|fentanyl|oxycodone|morphine|"
    r"hydrocodone|narcotic)", re.IGNORECASE)
_CLINICAL = re.compile(r"\b(patient|adverse (event|reaction)|allergic|overdose|dosing|dose|injur(y|ed)|harm)",
                       re.IGNORECASE)
_HEURISTICS: list[tuple[str, re.Pattern[str]]] = [
    ("temperature_excursion", re.compile(r"warm|temperature|excursion|logger|thaw|frozen|°c|\b\d+\s?c\b|cooler",
                                         re.IGNORECASE)),
    ("expired_short_dated", re.compile(r"expir|short[- ]dated|dating", re.IGNORECASE)),
    ("damaged_in_transit", re.compile(r"crush|broken|damag|dent|smashed|leaking carton", re.IGNORECASE)),
    ("wrong_item", re.compile(r"wrong|received size|instead of|not what we ordered", re.IGNORECASE)),
    ("overstock", re.compile(r"overstock|excess|census|no longer need|unopened", re.IGNORECASE)),
    ("defective_device", re.compile(r"defect|crack|leak|fail|malfunction|does not|doesn't|won't", re.IGNORECASE)),
]


class ReturnState(TypedDict, total=False):
    return_id: str
    request: dict[str, Any]
    classification: dict[str, Any]
    context: Annotated[dict[str, Any], merge_dict]
    triage: dict[str, Any]
    approval: dict[str, Any] | None
    disposition: dict[str, Any] | None
    record: dict[str, Any]
    degraded: Annotated[list[str], extend_list]
    latency_ms: Annotated[dict[str, float], merge_dict]
    usage: Annotated[dict[str, int], add_usage]


def thread_id_for(return_id: str) -> str:
    return f"return-{return_id}"


def initial_state(return_id: str, req: ReturnRequest) -> dict[str, Any]:
    return {"return_id": return_id, "request": req.model_dump(), "classification": {}, "context": {},
            "triage": {}, "approval": None, "disposition": None, "record": {}, **turn_reset()}


def heuristic_category(text: str) -> str:
    if _RECALL.search(text):
        return "recalled_lot"
    for category, pattern in _HEURISTICS:
        if pattern.search(text):
            return category
    return "other"


def case_text_of(state: ReturnState) -> str:
    req, cls, ctx = state["request"], state.get("classification") or {}, state.get("context") or {}
    product = ctx.get("product") or {}
    name = product.get("name") or req["product_id"]
    return f"{name} ({cls.get('category', 'other')}), lot {req['lot_id']}: {cls.get('reason_normalized', '')}"


def source_ids(ctx: dict[str, Any]) -> list[str]:
    ids = {h.get("return_id") for h in ctx.get("similar_cases", [])}
    ids |= {h.get("doc_id") for h in ctx.get("policies", []) + ctx.get("supplier_quality", [])}
    ids |= {r.get("rule_id") for r in ctx.get("rules", [])}
    return sorted(i for i in ids if i)


def frequent_returner_fact(count: int | None) -> str:
    """State the result of the frequent-returner check plainly. Live testing showed the model applying the
    "three or more returns" rule to a facility with two when it only saw the raw count."""
    if count is None:
        return "frequent_returner=UNKNOWN (the return count could not be checked)"
    verdict = "YES" if count >= FREQUENT_RETURNER_THRESHOLD else "NO"
    return (f"frequent_returner={verdict} ({count} prior returns in the last {FREQUENT_RETURNER_DAYS} days; "
            f"the threshold is {FREQUENT_RETURNER_THRESHOLD}). This check is already done for you.")


def supplier_has_open_capa(state: Any) -> tuple[bool, str]:
    ctx, lot = state.get("context") or {}, state["request"]["lot_id"]
    card = (ctx.get("supplier") or {}).get("scorecard") or {}
    for hit in ctx.get("supplier_quality", []):
        if lot and lot in hit.get("text", ""):
            return True, f"open CAPA {hit.get('doc_id')} covers lot {lot}"
    if float(card.get("defect_rate_pct", 0) or 0) >= CAPA_DEFECT_RATE_PCT:
        return True, f"supplier defect rate {card['defect_rate_pct']}% ≥ {CAPA_DEFECT_RATE_PCT}%"
    return False, ""


def disposition_fast_path(state: Any) -> tuple[str, str, str] | None:
    """Deterministic dispositions that never need the LLM. Returns (path name, disposition, reason)."""
    category = state["classification"]["category"]
    product = (state.get("context") or {}).get("product") or {}
    unit_cost = product.get("unit_cost")
    if category == "recalled_lot":
        return "recalled_lot", "return_to_manufacturer", "Recalled lot: return to manufacturer per POL-RECALL-02."
    if category == "temperature_excursion":
        capa, why = supplier_has_open_capa(state)
        if capa:
            return ("temperature_excursion_capa", "return_to_manufacturer",
                    f"Manufacturer-caused excursion ({why}); return for full credit per SOP-COLD-17.")
        return ("temperature_excursion", "reverse_distributor_destroy",
                "Excursion product cannot be released; destroy via reverse distributor per SOP-COLD-17.")
    if category == "expired_short_dated":
        return ("expired_short_dated", "reverse_distributor_destroy",
                "Short-dated or expired product is not restocked per POL-RET-01.")
    if (unit_cost is not None and unit_cost <= CREDIT_NO_RETURN_MAX_UNIT_COST
            and category in {"overstock", "wrong_item", "damaged_in_transit"}):
        return ("low_value", "credit_no_return",
                f"Unit cost ${unit_cost:.2f} ≤ ${CREDIT_NO_RETURN_MAX_UNIT_COST:.0f}: credit without return "
                "per POL-RET-01.")
    return None


def build_graph(runtime: Runtime) -> Any:
    db, settings = runtime.db, runtime.settings
    realm = settings.realm_id

    def returns_q(return_id: str) -> dict[str, Any]:
        return {"realm_id": realm, "return_id": return_id}

    @node("classify")
    def classify(state: ReturnState) -> dict[str, Any]:
        req = state["request"]
        reason = req["reason"]
        if req.get("recall_notice"):
            return {"classification": {"category": "recalled_lot", "reason_normalized": reason[:400],
                                       "confidence": 1.0, "source": "recall_notice"}}
        update: dict[str, Any] = {}
        try:
            result = runtime.get_llm().structured(
                f"{load_prompt('returns', 'classify')}\n\n---\n\n{load_prompt('returns', 'guardrails')}",
                f"Product: {req['product_id']} lot {req['lot_id']}, quantity {req['quantity']}\n\n"
                + untrusted("customer_input", reason),
                Classification,
            )
            cls = {**result.value.model_dump(), "source": "llm"}
            update["usage"] = result.usage
        except Exception as exc:
            cls = {"category": heuristic_category(reason), "reason_normalized": reason[:400], "confidence": 0.3,
                   "source": "heuristic"}
            update["degraded"] = [f"classify:llm_fallback:{exc.__class__.__name__}"]
        if _RECALL.search(reason) and cls["category"] != "recalled_lot":
            cls = {**cls, "category": "recalled_lot", "source": f"{cls['source']}+recall_keyword"}
        return {**update, "classification": cls}

    def resolve_supplier(req: dict[str, Any]) -> dict[str, Any] | None:
        proj = {"_id": 0, "supplier_id": 1, "name": 1, "scorecard": 1, "fda_registered": 1}
        if req.get("supplier_id"):
            return db[C.SUPPLIERS].find_one({"realm_id": realm, "supplier_id": req["supplier_id"]}, proj)
        prior = db[C.RETURNS].find_one(
            {"realm_id": realm, "product_id": req["product_id"], "lot_id": req["lot_id"],
             "supplier_id": {"$ne": None}}, {"_id": 0, "supplier_id": 1})
        if prior:
            found = db[C.SUPPLIERS].find_one({"realm_id": realm, "supplier_id": prior["supplier_id"]}, proj)
            if found:
                return found
        return db[C.SUPPLIERS].find_one({"realm_id": realm, "offers.product_id": req["product_id"]}, proj,
                                        sort=[("supplier_id", 1)])

    @node("gather_context", isolate=True)
    def gather_context(state: ReturnState) -> dict[str, Any]:
        req, cls = state["request"], state["classification"]
        category = cls["category"]
        ctx: dict[str, Any] = {}
        degraded: list[str] = []

        def attempt(key: str, fn: Any, default: Any) -> None:
            try:
                ctx[key] = fn()
            except Exception as exc:
                ctx[key] = default
                degraded.append(f"gather_context:{key}:{exc.__class__.__name__}")

        attempt("product", lambda: db[C.PRODUCTS].find_one(
            {"realm_id": realm, "product_id": req["product_id"]},
            {"_id": 0, "product_id": 1, "name": 1, "category": 1, "cold_chain": 1, "unit_cost": 1}) or {}, {})
        attempt("supplier", lambda: resolve_supplier(req) or {}, {})
        attempt("facility_returns_30d", lambda: db[C.RETURNS].count_documents({
            "realm_id": realm, "facility_id": req["facility_id"], "return_id": {"$ne": state["return_id"]},
            "created_at": {"$gte": utcnow() - timedelta(days=FREQUENT_RETURNER_DAYS)}}), None)
        if ctx.get("facility_returns_30d") is None:
            degraded.append("frequent_returner_check_unavailable")
        query = case_text_of({**state, "context": ctx})
        attempt("similar_cases", lambda: runtime.search(
            db[C.RETURNS], RETURNS_SPEC, query, settings, {"realm_id": realm, "category": category}, 5).hits, [])
        attempt("policies", lambda: runtime.search(
            db[C.KNOWLEDGE], KNOWLEDGE_SPEC, f"returns policy {category.replace('_', ' ')} {query}", settings,
            {"realm_id": realm}, 4).hits, [])
        supplier_id = (ctx.get("supplier") or {}).get("supplier_id", "")
        attempt("supplier_quality", lambda: runtime.search(
            db[C.KNOWLEDGE], KNOWLEDGE_SPEC, f"{supplier_id} {req['product_id']} lot {req['lot_id']} corrective action",
            settings, {"realm_id": realm, "doc_type": "supplier_quality"}, 3).hits, [])
        attempt("rules", lambda: runtime.procedures.retrieve(AGENT_ID, query, 3), [])
        return {"context": ctx, "degraded": degraded}

    def context_block(state: ReturnState) -> str:
        ctx = state.get("context") or {}
        product, supplier = ctx.get("product") or {}, ctx.get("supplier") or {}
        facts = [
            f"product: {product.get('product_id')} {product.get('name')} category={product.get('category')} "
            f"cold_chain={product.get('cold_chain')} unit_cost={product.get('unit_cost')}",
            f"supplier: {supplier.get('supplier_id')} {supplier.get('name')} scorecard={supplier.get('scorecard')}",
            frequent_returner_fact(ctx.get("facility_returns_30d")),
        ]
        sections = [
            Section("facts", facts, 100),
            Section("rules", [format_rules(ctx.get("rules", []))] if ctx.get("rules") else [], 90),
            Section("policies", [f"[{h.get('doc_id')}] {h.get('text', '')}"
                                 for h in ctx.get("policies", []) + ctx.get("supplier_quality", [])], 70),
            Section("similar_cases", [
                f"[{h.get('return_id')}] {h.get('case_text', '')} | decision={h.get('decision')} "
                f"disposition={h.get('disposition')} outcome={h.get('outcome')}"
                for h in ctx.get("similar_cases", [])], 50),
        ]
        fitted, _ = fit_sections(sections, settings.context_token_budget)
        return "\n\n".join(f"## {name}\n{body}" for name, body in fitted.items() if body) or "(no context found)"

    @node("triage")
    def triage(state: ReturnState) -> dict[str, Any]:
        req, cls, ctx = state["request"], state["classification"], state.get("context") or {}
        category = cls["category"]
        update: dict[str, Any] = {}
        if category == "recalled_lot":
            t = Triage(decision="approve_credit", confidence=1.0, flags=["recall_policy"],
                       reasoning="Recalled lots are accepted for full credit per POL-RECALL-02.")
        else:
            prompt = render(
                load_prompt("returns", "triage"),
                case=(f"return_id={state['return_id']} facility={req['facility_id']} order={req['order_id']} "
                      f"product={req['product_id']} lot={req['lot_id']} quantity={req['quantity']} "
                      f"order_value={req['order_value']} category={category} "
                      f"classification_confidence={cls.get('confidence')}"),
                customer=untrusted("customer_input", req["reason"]),
                context=untrusted("context", context_block(state)),
            )
            try:
                result = runtime.get_llm().structured(system_prompt("returns"), prompt, Triage)
                t, update["usage"] = result.value, result.usage
            except Exception as exc:
                t = Triage(decision="escalate_to_human", confidence=0.0, flags=["llm_unavailable"],
                           reasoning="Automated triage unavailable; routed to a returns specialist.")
                update["degraded"] = [f"triage:llm_fallback:{exc.__class__.__name__}"]
        t, guards = enforce_triage_guardrails(t, state)
        provided = {r.get("rule_id") for r in ctx.get("rules", [])}
        t.applied_rule_ids = [r for r in dict.fromkeys(t.applied_rule_ids) if r in provided]
        return {**update, "triage": {**t.model_dump(), "guardrails": guards}}

    def enforce_triage_guardrails(t: Triage, state: ReturnState) -> tuple[Triage, list[str]]:
        req, cls, ctx = state["request"], state["classification"], state.get("context") or {}
        category, reason = cls["category"], req["reason"]
        product = ctx.get("product") or {}
        guards: list[str] = []
        flags = list(dict.fromkeys(t.flags))

        def force(decision: str, flag: str, note: str) -> None:
            nonlocal t
            if flag not in flags:
                flags.append(flag)
            if t.decision != decision:
                guards.append(f"{flag}:{t.decision}->{decision}")
                t = t.model_copy(update={"decision": decision, "reasoning": f"{t.reasoning} [{note}]".strip()})

        if category == "recalled_lot":
            force("approve_credit", "recall_policy", "Recalled lot: full credit per POL-RECALL-02")
        else:
            if product.get("cold_chain") and category == "overstock" and t.decision in APPROVE_DECISIONS:
                force("reject", "refrigerated_non_returnable",
                      "Refrigerated overstock is non-returnable per POL-RET-01")
            if (ctx.get("facility_returns_30d") or 0) >= FREQUENT_RETURNER_THRESHOLD:
                force("escalate_to_human", "frequent_returner",
                      f"Facility has {ctx['facility_returns_30d']} returns in {FREQUENT_RETURNER_DAYS} days")
            if _CONTROLLED.search(reason):
                force("escalate_to_human", "controlled_substance", "Controlled-substance returns need DEA handling")
            if _CLINICAL.search(reason):
                force("escalate_to_human", "clinical_out_of_scope",
                      "Possible patient or adverse-event content; route to pharmacovigilance")
            if t.decision in APPROVE_DECISIONS and t.confidence < LOW_CONFIDENCE:
                force("escalate_to_human", "low_confidence", f"Triage confidence {t.confidence:.2f}")
        return t.model_copy(update={"flags": flags}), guards

    def after_triage(state: ReturnState) -> str:
        decision = state["triage"]["decision"]
        if decision == "escalate_to_human":
            return "escalate"
        return "disposition" if decision in APPROVE_DECISIONS else "persist"

    def base_fields(state: ReturnState) -> dict[str, Any]:
        req, cls, ctx = state["request"], state.get("classification") or {}, state.get("context") or {}
        tri = state.get("triage") or {}
        product, supplier = ctx.get("product") or {}, ctx.get("supplier") or {}
        return {
            "facility_id": req["facility_id"], "order_id": req["order_id"], "product_id": req["product_id"],
            "product_name": product.get("name"), "product_category": product.get("category"),
            "cold_chain": bool(product.get("cold_chain")), "lot_id": req["lot_id"],
            "supplier_id": supplier.get("supplier_id") or req.get("supplier_id"),
            "quantity": req["quantity"], "recall_notice": bool(req.get("recall_notice")),
            "reason_raw": req["reason"], "reason_normalized": cls.get("reason_normalized"),
            "category": cls.get("category"), "case_text": case_text_of(state),
            "classification_confidence": cls.get("confidence"),
            "decision": tri.get("decision"), "triage_confidence": tri.get("confidence"),
            "triage_reasoning": tri.get("reasoning"), "flags": tri.get("flags", []),
            "applied_rule_ids": tri.get("applied_rule_ids", []),
            "order_value": req["order_value"], "unit_cost": product.get("unit_cost"),
            "sources": source_ids(ctx), "thread_id": thread_id_for(state["return_id"]),
        }

    def write_return(return_id: str, fields: dict[str, Any], new_events: list[dict[str, Any]]) -> dict[str, Any]:
        """Upsert the return document; each status transition appends its events exactly once."""

        def txn(session: Any) -> dict[str, Any]:
            coll = db[C.RETURNS]
            existing = coll.find_one(returns_q(return_id), {"_id": 0, "status": 1}, session=session)
            now = utcnow()
            update: dict[str, Any] = {"$set": {**fields, "updated_at": now}}
            if existing is None:
                update["$setOnInsert"] = {"realm_id": realm, "return_id": return_id, "created_at": now,
                                          "outcome": None}
                new = [event("requested", fields["facility_id"], fields["reason_raw"]), *new_events]
                update["$push"] = {"events": {"$each": new}}
            elif existing.get("status") != fields.get("status") and new_events:
                update["$push"] = {"events": {"$each": new_events}}
            coll.update_one(returns_q(return_id), update, upsert=True, session=session)
            return coll.find_one(returns_q(return_id), {"_id": 0}, session=session) or {}

        return run_transaction(runtime.client, settings.mongodb_transactions, txn)

    @node("escalate")
    def escalate(state: ReturnState, config: RunnableConfig) -> dict[str, Any]:
        return_id, tri, cls = state["return_id"], state["triage"], state["classification"]
        req = state["request"]
        approval_id = approval_id_for(AGENT_ID, return_id, "escalation")
        fields = {**base_fields(state), "status": "escalated", "approval_id": approval_id}
        doc = write_return(return_id, fields, [event("escalated", AGENT_ID, "; ".join(tri.get("flags", [])),
                                                     approval_id=approval_id)])
        approval = runtime.approvals.request(ApprovalRequest(
            approval_id=approval_id, agent_id=AGENT_ID, kind="return_escalation",
            title=f"Return {return_id}: {cls['category'].replace('_', ' ')} from {req['facility_id']}",
            summary=f"{tri.get('reasoning', '')}\nFlags: {', '.join(tri.get('flags', [])) or '—'}\n"
                    "Approve = accept the return for credit; reject = deny the return.",
            amount_usd=req["order_value"], thread_id=thread_id_of(config),
            payload={"return_id": return_id, "case": {k: doc.get(k) for k in (
                "facility_id", "order_id", "product_id", "product_name", "lot_id", "supplier_id", "category",
                "case_text", "quantity", "order_value", "flags", "sources")},
                "triage": {k: tri.get(k) for k in ("decision", "reasoning", "confidence", "flags")},
                "options": {"approved": "approve_credit", "rejected": "reject"}},
        ))
        return {"approval": approval, "record": doc}

    @node("human_review")
    def human_review(state: ReturnState) -> dict[str, Any]:
        approval = state.get("approval") or {}
        approval_id = approval["approval_id"]
        payload = {k: approval.get(k) for k in ApprovalRequest.model_fields}
        decision = ApprovalDecision.model_validate(interrupt(payload))
        recorded = runtime.approvals.record_decision(approval_id, decision) or approval
        approved = recorded.get("status") in {"approved", "executed"}
        tri = dict(state["triage"])
        tri.update({
            "decision": "approve_credit" if approved else "reject",
            "flags": [*tri.get("flags", []), "human_reviewed"],
            "decided_by": recorded.get("decided_by", decision.decided_by),
            "reasoning": f"{tri.get('reasoning', '')} [Human review: {recorded.get('note') or decision.note}]".strip(),
        })
        return {"approval": recorded, "triage": tri}

    def after_review(state: ReturnState) -> str:
        return "disposition" if state["triage"]["decision"] in APPROVE_DECISIONS else "persist"

    fast_path = disposition_fast_path

    @node("disposition")
    def disposition(state: ReturnState) -> dict[str, Any]:
        fast = fast_path(state)
        if fast:
            name, choice, reason = fast
            return {"disposition": {"disposition": choice, "reason": reason, "path": f"fast_path:{name}"}}
        product = (state.get("context") or {}).get("product") or {}
        update: dict[str, Any] = {}
        prompt = render(
            load_prompt("returns", "disposition"),
            case=(f"return_id={state['return_id']} category={state['classification']['category']} "
                  f"decision={state['triage']['decision']} cold_chain={bool(product.get('cold_chain'))} "
                  f"unit_cost={product.get('unit_cost')}"),
            customer=untrusted("customer_input", state["request"]["reason"]),
            context=untrusted("context", context_block(state)),
        )
        try:
            result = runtime.get_llm().structured(system_prompt("returns"), prompt, DispositionChoice)
            choice, path = result.value, "llm"
            update["usage"] = result.usage
        except Exception as exc:
            choice = DispositionChoice(disposition="quarantine", reason="Automated disposition unavailable; "
                                       "quarantine pending QA review.")
            path = "fallback:quarantine"
            update["degraded"] = [f"disposition:llm_fallback:{exc.__class__.__name__}"]
        if choice.disposition == "return_to_stock" and product.get("cold_chain"):
            choice = DispositionChoice(disposition="quarantine",
                                       reason=f"{choice.reason} [Refrigerated product is never restocked; "
                                              "quarantined for QA review per POL-RET-01.]".strip())
            path = f"{path}+guard:cold_chain"
        return {**update, "disposition": {**choice.model_dump(), "path": path}}

    @node("persist")
    def persist(state: ReturnState) -> dict[str, Any]:
        return_id, tri = state["return_id"], state["triage"]
        disp = state.get("disposition") or {}
        approval = state.get("approval") or {}
        decision = tri["decision"]
        approved = decision in APPROVE_DECISIONS
        status = "rejected" if not approved else ("disposed" if disp.get("disposition") else "approved")
        actor = tri.get("decided_by") or AGENT_ID
        fields = {
            **base_fields(state), "status": status,
            "disposition": disp.get("disposition"), "disposition_reason": disp.get("reason"),
            "disposition_path": disp.get("path"),
            "approval_id": approval.get("approval_id"), "escalated": bool(approval),
        }
        new_events = [event("approved" if approved else "rejected", actor, f"decision={decision}")]
        if disp.get("disposition"):
            new_events.append(event("disposed", AGENT_ID, disp.get("reason", ""), disposition=disp["disposition"],
                                    path=disp.get("path")))
        doc = write_return(return_id, fields, new_events)
        update: dict[str, Any] = {"record": doc}
        if approval.get("approval_id") and approved:
            runtime.approvals.mark_executed(approval["approval_id"], {
                "return_id": return_id, "decision": decision, "disposition": disp.get("disposition")})
            update["approval"] = runtime.approvals.get(approval["approval_id"]) or approval
        if approved and fields["category"] in QUALITY_CATEGORIES:
            try:
                analytics.update_supplier_scorecard(db, settings, fields["supplier_id"])
            except Exception as exc:
                update["degraded"] = [f"persist:scorecard:{exc.__class__.__name__}"]
        return update

    g = StateGraph(ReturnState)
    for name, fn in [("classify", classify), ("gather_context", gather_context), ("triage", triage),
                     ("escalate", escalate), ("human_review", human_review), ("disposition", disposition),
                     ("persist", persist)]:
        g.add_node(name, fn)
    g.add_edge(START, "classify")
    g.add_edge("classify", "gather_context")
    g.add_edge("gather_context", "triage")
    g.add_conditional_edges("triage", after_triage, ["escalate", "disposition", "persist"])
    g.add_edge("escalate", "human_review")
    g.add_conditional_edges("human_review", after_review, ["disposition", "persist"])
    g.add_edge("disposition", "persist")
    g.add_edge("persist", END)
    return g.compile(checkpointer=runtime.checkpointer)
