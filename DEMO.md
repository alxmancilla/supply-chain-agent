# Presenter script (≈15 minutes)

One storyline across the supply chain: **Plan/Source** (Reorder) → **Deliver** (Resolution) →
**Return** (Returns), with outcomes feeding back into supplier scorecards and rule weights.

## Before you start

```bash
uv run supply-chain-agent validate --reset   # restore seed data; waits for the 6 search indexes
uv run supply-chain-agent serve              # API :8000, reorder worker, UI :8501
```

- **Approve scripted orders before the demo starts.** `serve` runs the reorder worker, which processes the two
  seeded alerts as soon as it starts. To walk through them by hand on stage, use
  `serve --no-worker`, or run `api` and `ui` separately.
- **Make MED-3017 auto-approve reliably** (optional). The Reorder prompt prefers rebuilding safety stock:
  ≈1,280 units × $5.60 ≈ $7,168. That is over the default `REORDER_AUTO_APPROVE_MAX_USD=5000`, so it goes to
  approval. Set `REORDER_AUTO_APPROVE_MAX_USD=8000` before `serve` to show an auto-approval, or keep the
  default and show it landing in the inbox.
- **Same steps from the CLI:** `ask`, `approvals`, `decide` (see README).

## 1. Overview (1 min)
- **Overview** page: one Atlas cluster holds operational data, a knowledge corpus with autoEmbed, memories,
  rules, approvals and LangGraph checkpoints.
- The KPIs show 3 disrupted shipments, 2 open reorder alerts and 5 active rules.
- **Readiness** shows the 6 search indexes as queryable.

## 2. Replenishment (4 min) — *Plan / Source*
Seeded situation at **DC-TX**:

| Alert | Stock | Coverage gap | Options |
|---|---|---|---|
| `MED-3017` IV sets | 420 units, 2 days | 780 units (ROP 1,200) | Sterion Medical $5.60 (FDA), Value Surgical $4.40 (not FDA; allowed for med-surg, 9-day lead time) |
| `LAB-0331` flu test kits | 35 kits | 85 kits (ROP 120) | Clarity Diagnostics $142 (FDA), QuickTest Global $99 (**not FDA**) |

1. **Replenishment** page → process the **MED-3017** alert. Open the PO's **context packet**: sources and record
   counts, the token budget report, guardrails, nodes run and the recommendation snapshot. Explain the
   auto-approve policy: high confidence **and** ≤ `REORDER_AUTO_APPROVE_MAX_USD`.
2. Process the **LAB-0331** alert.
   - Laboratory products require an FDA-registered supplier. An active rule also prefers Clarity Diagnostics,
     and a seeded episode records a procurement rejection of QuickTest.
   - If the model still picks QuickTest, the guardrail rejects the draft and it is redrafted (up to 3 attempts,
     then escalated).
   - At ≈$12–18k the order goes to the **Approvals** inbox.
3. **Reject** it with a note:
   - The alert is requeued with `rejection_count=1`, and the decision is written to short-term memory.
   - Processing it again creates a fresh approval.
   - Three rejections escalate the alert.

## 3. Shipment resolution (5 min) — *Deliver*
1. **Resolution copilot** → *"SH-1043 is late…"*. Open the evidence and point out:
   - the shipment: NDC-1043 carboplatin to DC-AZ, delayed 3 days by a manufacturer allocation; DC-AZ has
     ≈3.8 days of supply;
   - a **transfer option** of 200 surplus units at DC-TX (REDIST playbook);
   - the **TX-AZ carrier options** from the carrier graph: Carrier A 24 h ≈ $1,805, Carrier B 36 h ≈ $1,046;
   - the **planner preference** memory (premium carriers for oncology);
   - citations such as `[SOP-EXP-01]` and `[RG-TX-AZ]`, and the per-node latency and token usage.
2. The proposal pauses with an **approval card**. `RESOLUTION_AUTO_APPROVE_MAX_USD=0` means every
   state change needs a human. **Approve** it, then show the shipment on its new carrier, or the scheduled
   transfer, on **Shipments & carriers**.
3. *"SH-2048 is on temperature hold…"*: only cold-chain certified carriers (A and C) are offered. If the model
   proposes an uncertified carrier, the proposal is blocked and `degraded` shows `proposal_blocked:…`.
4. *"Going forward, always …"* creates a **standing rule** approval. After approval the rule is active and
   appears on **Memory & procedures**.

## 4. Returns (4 min) — *Return*
1. **Returns → Submit** with the defaults: FAC-201, insulin COLD-2048, lot `L-2048-07`, warm on arrival.
   - Classified as `temperature_excursion` and triaged (normally `approve_credit`; the triage decision comes from
     the LLM, checked by guardrails).
   - A **deterministic fast path** routes it to `return_to_manufacturer`, because PolarBio has an open CAPA on
     that lot. No LLM disposition is needed.
2. Change the facility to **FAC-305** (three returns in 30 days) and submit again.
   - The frequent-returner guardrail **escalates** it, and the approval card appears in the same inbox used by
     the other agents.
   - Approve → `approve_credit` and a disposition. Reject → `rejected`.
3. **Returns → Returns** list: record **incorrect** feedback on a return.
   - The rules it applied lose weight (−0.5).
   - The evaluator **proposes** a corrective rule, which waits in the inbox. It is not active until approved,
     so learned rules can't be used for prompt injection.
4. **Root cause** for `COLD-2048`:
   - Excursions cluster on lot `L-2048-07` from PolarBio (SUP-COLD).
   - Approved quality returns raise its `defect_rate_pct` and lower its `quality_score`. The Reorder agent
     reads that scorecard when choosing suppliers.

## 5. Close (1 min)
- `GET /metrics` (Prometheus) and `GET /runs` (latency, tokens and degraded markers for each agent turn).
- `supply-chain-agent mcp`: the same tools from any MCP client. Actions still go through approvals.
- Reset for the next audience: **Overview → Danger zone → Reset demo data**, or `validate --reset`.
