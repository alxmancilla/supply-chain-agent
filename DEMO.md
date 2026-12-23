# Presenter script (≈15 minutes)

Before the demo, run `uv run supply-chain-agent validate --reset`, then `uv run supply-chain-agent serve`,
and open http://localhost:8501.

## 1. Overview (1 min)
One Atlas cluster holds operational data, a knowledge corpus with autoEmbed, memory, rules,
approvals and LangGraph checkpoints. Three agents share them. Readiness shows that all 6 search
indexes are queryable.

## 2. Replenishment (4 min) — *Plan / Source*
1. **Replenishment** page: `MED-3017 @ DC-TX` and `LAB-0331 @ DC-TX` sit below their reorder points, and
   alerts are pending. If the worker is running, they are already being processed.
2. Process the **MED-3017** alert. A high-confidence order from Sterion Medical under $5,000 is **auto-approved**
   by policy. Open its **context packet**: sources, token budget, guardrails, and the rules it applied.
3. Process the **LAB-0331** alert. The cheapest supplier (QuickTest Global) is **not FDA registered**. The
   guardrail rejects it and the agent redrafts with Clarity Diagnostics. This follows the seeded rule and
   echoes the seeded episode where a planner rejected the same choice.
4. Larger orders pause in the **Approvals** inbox. Reject one: the alert is requeued with
   `rejection_count=1`, and the decision is written to short-term memory.

## 3. Shipment resolution (5 min) — *Deliver*
1. **Resolution copilot** → "SH-1043 is late…". Point out:
   - the parallel retrieval branches;
   - the transfer option from DC-TX;
   - the TX-AZ carrier options from the carrier graph;
   - the planner preference memory;
   - the citations `[SOP-EXP-01]`, `[RG-TX-AZ]`.
2. The proposal pauses for approval. **Approve** it and show the shipment now on the new carrier
   (**Shipments & carriers** page).
3. "SH-2048 is on temperature hold…" — only cold-chain certified carriers are offered (a guardrail plus an active rule).
4. "Going forward, always …" — this creates a **standing rule** that becomes active after approval. Show it on the
   **Memory & procedures** page.

## 4. Returns (4 min) — *Return*
1. Submit the default insulin excursion return (lot `L-2048-07`). It is classified as `temperature_excursion` and
   routed by a deterministic fast path to `return_to_manufacturer`, because the supplier has an open CAPA.
2. Submit a return from `FAC-305` (three returns in 30 days). It is escalated to a human through the same inbox.
3. Record **incorrect** feedback on a return. The applied rules lose weight, and the evaluator *proposes* a
   corrective rule. It does **not** go live until it is approved (no prompt injection through learned rules).
4. **Root cause** for `COLD-2048`: excursions cluster on one lot from PolarBio, and the supplier scorecard
   drops. The Reorder agent now sees the lower quality score.

## 5. Close (1 min)
Show `/metrics`, `agent_runs` (latency, tokens, degraded markers), and the MCP server
(`supply-chain-agent mcp`).
