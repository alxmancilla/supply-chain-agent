"""Streamlit console for the three agents. Pure HTTP client of the FastAPI service."""

from typing import Any
from uuid import uuid4

import pandas as pd
import streamlit as st

from supply_chain_agent.ui.client import APIClient, APIError

st.set_page_config(page_title="Healthcare Distribution Agents", page_icon="🏥", layout="wide")


@st.cache_resource
def api() -> APIClient:
    return APIClient()


def call(fn: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except APIError as exc:
        st.error(f"API error {exc.status}: {exc.detail}")
        return None


def table(rows: list[dict] | None, columns: list[str] | None = None, height: int | None = None) -> None:
    if not rows:
        st.caption("Nothing here yet.")
        return
    df = pd.DataFrame(rows)
    if columns:
        df = df[[c for c in columns if c in df.columns]]
    st.dataframe(df, use_container_width=True, hide_index=True, height=height)


def approver() -> str:
    return st.session_state.setdefault("approver", "ops.director")


def approval_card(approval: dict[str, Any], key: str) -> Any:
    """Approve/Reject card used by every page. Returns the decision response when clicked."""
    with st.container(border=True):
        amount = approval.get("amount_usd")
        st.markdown(f"**⏸ Awaiting approval — {approval.get('title', '')}**")
        cols = st.columns(4)
        cols[0].metric("Agent", approval.get("agent_id", ""))
        cols[1].metric("Kind", approval.get("kind", ""))
        cols[2].metric("Amount", f"${amount:,.2f}" if amount is not None else "—")
        cols[3].metric("Approval", approval.get("approval_id", "")[-8:])
        if approval.get("summary"):
            st.caption(approval["summary"])
        note = st.text_input("Note", key=f"note-{key}")
        a, r = st.columns(2)
        if a.button("✅ Approve", key=f"approve-{key}", use_container_width=True, type="primary"):
            return call(api().decide, approval["approval_id"], True, approver(), note)
        if r.button("❌ Reject", key=f"reject-{key}", use_container_width=True):
            return call(api().decide, approval["approval_id"], False, approver(), note)
    return None


def turn_details(turn: dict[str, Any]) -> None:
    if turn.get("degraded"):
        st.warning("Degraded: " + ", ".join(turn["degraded"]))
    with st.expander("Evidence, context manifest and telemetry"):
        data = turn.get("data", {})
        if data.get("manifest"):
            st.markdown("**Context manifest**")
            st.json(data["manifest"], expanded=False)
        if data.get("evidence"):
            st.markdown("**Evidence**")
            st.json(data["evidence"], expanded=False)
        rest = {k: v for k, v in data.items() if k not in {"manifest", "evidence"}}
        if rest:
            st.json(rest, expanded=False)
        c1, c2 = st.columns(2)
        c1.markdown("**Latency (ms)**")
        c1.json(turn.get("latency_ms", {}), expanded=False)
        c2.markdown("**Token usage**")
        c2.json(turn.get("usage", {}), expanded=False)


# ── pages ─────────────────────────────────────────────────────────────────────
def overview_page() -> None:
    st.title("🏥 Healthcare Distribution Agents")
    st.caption("One MongoDB Atlas cluster · three LangGraph agents · one approvals inbox")
    data = call(api().get, "/overview")
    if data:
        cols = st.columns(6)
        cols[0].metric("Pending approvals", data["pending_approvals"])
        cols[1].metric("Delayed shipments", data["delayed_shipments"])
        cols[2].metric("Open reorder alerts", data["open_alerts"])
        cols[3].metric("Escalated alerts", data["escalated_alerts"])
        cols[4].metric("Returns needing review", data["open_returns"])
        cols[5].metric("Active / proposed rules", f"{data['active_rules']} / {data['proposed_rules']}")
        circuit = data.get("circuit", {})
        if circuit.get("open"):
            st.error(f"LLM circuit breaker open until {circuit.get('opened_until')}")
            if st.button("Reset circuit breaker"):
                call(api().post, "/system/circuit/reset")
                st.rerun()
    st.markdown(
        """
**The story**
1. **Reorder** — stock drops at a DC; the agent drafts a purchase order from an FDA-registered supplier.
2. **Resolution** — the inbound shipment is late or on temperature hold; the agent recommends an expedite,
   carrier switch or inter-DC transfer using the carrier/lane graph.
3. **Returns** — damaged, excursion or recalled product comes back; the agent triages it and routes it.
4. **Feedback** — return outcomes update supplier scorecards and rule weights that the other agents use.
"""
    )
    st.subheader("Readiness")
    ready = call(api().get, "/ready")
    if ready:
        table(ready["checks"])
    with st.expander("Danger zone"):
        confirm = st.checkbox("I understand this deletes this realm's operational demo data")
        if st.button("Reset demo data", disabled=not confirm):
            st.json(call(api().post, "/system/reset-demo"))


RESOLUTION_PROMPTS = [
    "SH-1043 is late. What should we do to protect oncology infusions at DC-AZ?",
    "SH-2048 is on temperature hold at DC-CA. How do we recover?",
    "Which carriers can move 18,000 lb of refrigerated product on TX-CA?",
    "Going forward, always check inter-DC transfers before paying for an expedite on oncology product.",
    "What does our expedite SOP require for approvals above $5,000?",
    "What do you remember about my carrier preferences?",
]


def resolution_page() -> None:
    st.title("🚚 Shipment Resolution Copilot")
    ss = st.session_state
    ss.setdefault("res_thread", f"res-{uuid4().hex[:8]}")
    ss.setdefault("res_history", [])
    top = st.columns([3, 1])
    prompt = top[0].selectbox("Scenario", ["—"] + RESOLUTION_PROMPTS)
    if top[1].button("New conversation", use_container_width=True):
        ss.res_thread, ss.res_history = f"res-{uuid4().hex[:8]}", []
        st.rerun()
    st.caption(f"Thread `{ss.res_thread}`")
    for i, item in enumerate(ss.res_history):
        with st.chat_message(item["role"]):
            st.markdown(item["content"])
            if item.get("turn"):
                turn_details(item["turn"])
                approval = item["turn"].get("approval")
                if approval and item.get("pending"):
                    result = approval_card(approval, f"res-{i}")
                    if result:
                        item["pending"] = False
                        resumed = result.get("turn") or {}
                        ss.res_history.append({"role": "assistant", "content": resumed.get("answer", ""),
                                               "turn": resumed})
                        st.rerun()
    question = st.chat_input("Ask about a shipment, carrier, policy or give a standing rule…")
    if prompt != "—" and st.button("Run scenario"):
        question = prompt
    if question:
        ss.res_history.append({"role": "user", "content": question})
        with st.spinner("Agent working…"):
            turn = call(api().post, "/resolution/chat", {"message": question, "thread_id": ss.res_thread})
        if turn:
            ss.res_history.append({"role": "assistant", "content": turn["answer"], "turn": turn,
                                   "pending": turn["status"] == "awaiting_approval"})
        st.rerun()


def reorder_page() -> None:
    st.title("📦 Replenishment Control Tower")
    c = st.columns(4)
    if c[0].button("Simulator tick", use_container_width=True):
        st.json(call(api().post, "/simulator/tick"), expanded=False)
    if c[1].button("Process next pending alert", use_container_width=True):
        with st.spinner("Agent working…"):
            st.session_state["reorder_turns"] = call(api().post, "/reorder/drain", limit=1) or []
    if c[2].button("Extract supplier rules", use_container_width=True):
        st.json(call(api().post, "/reorder/extract-procedures"), expanded=False)
    if c[3].button("Refresh", use_container_width=True):
        st.rerun()
    for i, turn in enumerate(st.session_state.get("reorder_turns", [])):
        st.markdown(f"**{turn['status']}** — {turn['answer']}")
        if turn.get("approval") and turn["status"] == "awaiting_approval":
            if approval_card(turn["approval"], f"reorder-{i}"):
                st.session_state["reorder_turns"] = []
                st.rerun()
        turn_details(turn)

    st.subheader("Inventory")
    inv = call(api().get, "/inventory") or []
    table(inv, ["product_id", "dc_id", "category", "on_hand", "on_order", "reorder_point", "daily_use",
                "days_of_stock", "below_rop"])
    left, right = st.columns(2)
    with left:
        st.subheader("Reorder alerts")
        alerts = call(api().get, "/reorder/alerts") or []
        table(alerts, ["alert_id", "product_id", "dc_id", "status", "days_of_stock", "rejection_count", "source"])
        pending = [a["alert_id"] for a in alerts if a.get("status") == "pending"]
        if pending:
            choice = st.selectbox("Process alert", pending)
            if st.button("Run reorder agent"):
                with st.spinner("Agent working…"):
                    turn = call(api().post, f"/reorder/alerts/{choice}/process")
                if turn:
                    st.session_state["reorder_turns"] = [turn]
                    st.rerun()
    with right:
        st.subheader("Purchase orders")
        table(call(api().get, "/purchase-orders") or [],
              ["po_id", "product_id", "dc_id", "supplier_id", "quantity", "total_cost", "status", "source"])
        pos = [p for p in (call(api().get, "/purchase-orders") or []) if p.get("context_manifest")]
        if pos:
            pick = st.selectbox("📦 Context packet for", [p["po_id"] for p in pos])
            st.json(next(p for p in pos if p["po_id"] == pick)["context_manifest"], expanded=False)


def returns_page() -> None:
    st.title("↩️ Returns & Recalls")
    tab_submit, tab_list, tab_qa, tab_rca = st.tabs(["Submit return", "Returns", "Ask", "Root cause"])
    with tab_submit:
        with st.form("return"):
            c = st.columns(3)
            facility = c[0].text_input("Facility", "FAC-118")
            order = c[1].text_input("Order", "SO-55120")
            product = c[2].selectbox("Product", ["COLD-2048", "MED-3017", "NDC-2201", "NDC-7781", "MED-3110",
                                                 "LAB-0331", "PPE-0410", "NDC-1043", "COLD-5120", "MED-0084"])
            c = st.columns(3)
            lot = c[0].text_input("Lot", "L-2048-07")
            value = c[1].number_input("Order value ($)", min_value=0.0, value=1200.0)
            recall = c[2].checkbox("Manufacturer recall notice")
            reason = st.text_area("Reason", "Insulin pens arrived warm; data logger shows 12 °C for 3 hours.")
            submitted = st.form_submit_button("Submit return", type="primary")
        if submitted:
            with st.spinner("Agent working…"):
                st.session_state["return_turn"] = call(api().post, "/returns", {
                    "facility_id": facility, "order_id": order, "product_id": product, "lot_id": lot,
                    "reason": reason, "order_value": value, "recall_notice": recall})
        turn = st.session_state.get("return_turn")
        if turn:
            st.markdown(turn["answer"])
            if turn["status"] == "awaiting_approval" and turn.get("approval"):
                result = approval_card(turn["approval"], "return")
                if result:
                    st.session_state["return_turn"] = result.get("turn")
                    st.rerun()
            turn_details(turn)
    with tab_list:
        rows = call(api().get, "/returns") or []
        table(rows, ["return_id", "facility_id", "product_id", "lot_id", "category", "decision", "disposition",
                     "status", "outcome", "created_at"])
        open_ids = [r["return_id"] for r in rows if not r.get("outcome")]
        if open_ids:
            with st.form("feedback"):
                rid = st.selectbox("Record outcome for", open_ids)
                outcome = st.radio("Decision was", ["correct", "incorrect"], horizontal=True)
                notes = st.text_input("Notes")
                if st.form_submit_button("Submit feedback"):
                    st.json(call(api().post, f"/returns/{rid}/feedback", {"outcome": outcome, "notes": notes}))
    with tab_qa:
        q = st.text_input("Question", "Which lots have repeated temperature excursions?")
        if st.button("Ask"):
            answer = call(api().post, "/returns/qa", {"question": q})
            if answer:
                st.markdown(answer.get("answer", ""))
                st.json(answer.get("sources", []), expanded=False)
    with tab_rca:
        c = st.columns(3)
        product = c[0].text_input("Product (optional)", "COLD-2048")
        supplier = c[1].text_input("Supplier (optional)", "")
        days = c[2].number_input("Days", 7, 365, 90)
        if st.button("Analyze"):
            with st.spinner("Analyzing…"):
                rca = call(api().post, "/returns/root-cause", {"product_id": product or None,
                                                               "supplier_id": supplier or None, "days": int(days)})
            if rca:
                st.markdown(rca.get("narrative", ""))
                st.json(rca.get("analytics", {}), expanded=False)


def approvals_page() -> None:
    st.title("✅ Approvals Inbox")
    st.session_state["approver"] = st.text_input("Approving as", approver())
    status = st.radio("Status", ["pending", "approved", "rejected", "executed"], horizontal=True)
    rows = call(api().get, "/approvals", status=status) or []
    if status != "pending":
        table(rows, ["approval_id", "agent_id", "kind", "title", "amount_usd", "status", "decided_by", "note"])
        return
    if not rows:
        st.success("Inbox zero.")
    for row in rows:
        result = approval_card(row, row["approval_id"])
        if result:
            answer = (result.get("turn") or {}).get("answer")
            st.success(answer or f"Recorded: {result['approval']['status']}")
            st.rerun()


def memory_page() -> None:
    st.title("🧠 Memory & Procedures")
    agent = st.selectbox("Agent", ["resolution", "reorder", "returns"])
    st.subheader("Procedures (rule lifecycle: proposed → approved → active, weighted by outcomes)")
    table(call(api().get, "/procedures", agent_id=agent) or [],
          ["rule_id", "status", "category", "rule", "weight", "applied_count", "evidence_count", "source"])
    st.subheader("Memories")
    kind = st.radio("Kind", ["semantic", "episodic", "short_term"], horizontal=True)
    table(call(api().get, "/memories", agent_id=agent, kind=kind) or [],
          ["memory_id", "content", "seen_count", "created_at"])
    if st.button("Preview consolidation"):
        st.json(call(api().post, "/memories/consolidate", {"agent_id": agent, "dry_run": True}))


def shipments_page() -> None:
    st.title("🗺️ Shipments & Carriers")
    table(call(api().get, "/shipments") or [],
          ["shipment_id", "product_id", "dc_id", "supplier_id", "carrier_id", "lane_id", "status", "delay_days",
           "eta", "reason"])
    c = st.columns(3)
    lane = c[0].text_input("Lane", "TX-CA")
    weight = c[1].number_input("Weight (lb)", 0, 40000, 18000)
    cold = c[2].checkbox("Cold chain", True)
    result = call(api().get, "/carriers/options", lane_id=lane, weight_lb=weight or None, cold_chain=cold)
    if result:
        table(result["options"])
        if result.get("alternative_routes"):
            st.markdown("**Alternative routes**")
            table(result["alternative_routes"])


pages = st.navigation([
    st.Page(overview_page, title="Overview", icon="🏥", default=True),
    st.Page(resolution_page, title="Resolution copilot", icon="🚚", url_path="resolution"),
    st.Page(reorder_page, title="Replenishment", icon="📦", url_path="reorder"),
    st.Page(returns_page, title="Returns", icon="↩️", url_path="returns"),
    st.Page(approvals_page, title="Approvals", icon="✅", url_path="approvals"),
    st.Page(shipments_page, title="Shipments & carriers", icon="🗺️", url_path="shipments"),
    st.Page(memory_page, title="Memory & procedures", icon="🧠", url_path="memory"),
])
pages.run()
