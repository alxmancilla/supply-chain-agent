# Demo script (about 15 minutes)

The demo follows one story across the supply chain:

1. **Reorder**: buy more stock.
2. **Resolution**: get late shipments back on track.
3. **Returns**: handle items that come back.

What happens in returns then changes supplier scores and rule weights. The other agents use them.

## Before you start

```bash
uv run supply-chain-agent validate --reset   # put the demo data back and wait for the 6 search indexes
uv run supply-chain-agent serve              # start the API (port 8000), the reorder worker, and the UI (port 8501)
```

- **The worker acts right away.** `serve` starts the reorder worker. It handles the two demo alerts as soon as
  it starts. If you want to handle them by hand during the demo, run `serve --no-worker`.
- **MED-3017 usually needs approval.** The Reorder agent also refills the safety stock, and orders more when
  use is rising. In testing it ordered 1,800 units × $5.60 = $10,080. That is over the $5,000 auto-approve
  limit. To show an order that is approved on its own, set `REORDER_AUTO_APPROVE_MAX_USD=12000` before you run
  `serve`. Or keep the limit and show the order going to the approvals list.
- **You can also use the command line.** The `ask`, `approvals`, and `decide` commands do the same things.
  See the README.

## 1. Overview (1 minute)

- Open the **Overview** page. Explain that one Atlas cluster holds everything: business data, documents,
  memories, rules, approvals, and the agents' saved progress.
- The numbers show 3 shipments with problems, 2 open reorder alerts, and 5 active rules.
- Under **Readiness**, all 6 search indexes show as ready.

## 2. Reorder (4 minutes)

The demo data has two problems at the Dallas warehouse (**DC-TX**):

| Alert | Stock | Shortfall | Suppliers |
|---|---|---|---|
| `MED-3017` IV sets | 420 units (2 days left) | 780 units | Sterion Medical, $5.60, FDA registered. Value Surgical, $4.40, not FDA registered. That is allowed for this product, but delivery takes 9 days. |
| `LAB-0331` flu test kits | 35 kits | 85 kits | Clarity Diagnostics, $142, FDA registered. QuickTest Global, $99, **not FDA registered**. |

1. Go to **Replenishment** and handle the **MED-3017** alert. Open the order's **context packet**. It shows
   which facts the agent used, how much of the size limit it used, which checks ran, and which steps ran.
   Explain the rule: an order is approved on its own only if the agent is confident **and** the cost is at or
   below `REORDER_AUTO_APPROVE_MAX_USD`.
2. Handle the **LAB-0331** alert.
   - Lab tests may only come from FDA-registered suppliers.
   - An active rule also says to prefer Clarity Diagnostics.
   - Memory has a past case where a person rejected QuickTest.
   - If the agent still picks QuickTest, the check rejects it and the agent tries again. After 3 tries, the
     alert goes to a person.
   - The order costs about $12,000 to $21,000 (in testing: 150 kits, $21,300), so it goes to the **Approvals** list.
3. **Reject** that order and add a note.
   - The alert goes back in the queue and its rejection count becomes 1.
   - The decision is saved to short-term memory.
   - Handling the alert again creates a new approval.
   - After 3 rejections, the alert goes to a person.

## 3. Resolution (5 minutes)

1. Go to **Resolution copilot** and pick *"SH-1043 is late…"*. Open the facts behind the answer and point out:
   - **The shipment.** It is cancer medicine (carboplatin) going to the Phoenix warehouse. It is 3 days late
     because the maker cut supply. Phoenix has about 3.8 days of stock left.
   - **A transfer.** Dallas has 200 extra units it can send.
   - **Carriers for the Texas–Arizona route.** Carrier A takes 24 hours and costs about $1,805. Carrier B takes
     36 hours and costs about $1,046.
   - **A saved preference.** The planner prefers fast carriers for cancer medicine.
   - **Sources.** The answer cites documents like `[SOP-EXP-01]` and `[RG-TX-AZ]`. It also shows the time and
     AI usage for each step.
2. The agent pauses and shows an **approval card**. By default, every change needs a person, because
   `RESOLUTION_AUTO_APPROVE_MAX_USD=0`. **Approve** it. Then open **Shipments & carriers** and show the new
   carrier, or the planned transfer.
3. Pick *"SH-2048 is on temperature hold…"*. Only carriers that can keep products cold (A and C) are offered.
   If the AI model picks another carrier, the plan is blocked and `degraded` shows `proposal_blocked:…`.
4. Type a message that starts with *"Going forward, always …"*. The agent asks for approval to save a
   **standing rule**. After approval, the rule is active and shows on **Memory & procedures**.

## 4. Returns (4 minutes)

1. Go to **Returns → Submit return** and keep the default values: facility FAC-201, insulin COLD-2048,
   lot `L-2048-07`, arrived warm.
   - The agent marks it as a temperature problem and decides what to do. This is usually "give credit". The
     AI model makes this choice, and fixed rules check it.
   - A **fixed rule** sends the insulin back to the maker. The maker (PolarBio) has an open quality problem on
     this lot. The AI model is not needed for this step.
2. Change the facility to **FAC-305** and submit again. This facility already has 3 returns in the last 30 days.
   - The agent sends it to a person. The approval card shows in the same list the other agents use.
   - If you approve, the facility gets credit and the agent decides where the item goes. If you reject, the
     return is rejected.
3. Go to **Returns → Returns** and mark a decision as **incorrect**.
   - The rules used for that decision lose weight.
   - The agent **suggests** a new rule. It waits in the approvals list. It does not work until a person
     approves it. This way, a learned rule cannot slip bad instructions into the agents.
4. Go to **Root cause** and enter `COLD-2048`.
   - Most temperature problems come from one lot (`L-2048-07`) from one maker (PolarBio, SUP-COLD).
   - Confirmed quality returns raise that maker's defect rate and lower its quality score. The Reorder agent
     sees this score when it picks a supplier.

## 5. Wrap up (1 minute)

- Show `GET /metrics` and `GET /runs`. They show the time, AI usage, and problems for every agent request.
- Show `supply-chain-agent mcp`. Other AI tools can use the same actions, and changes still need approval.
- To reset for the next group, use **Overview → Danger zone → Reset demo data**, or run `validate --reset`.
