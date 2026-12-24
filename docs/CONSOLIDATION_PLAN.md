# Plan for joining four projects into one

This project now holds the work of four older projects:

| Older project | Its part in the story | What we kept |
|---|---|---|
| `alxmancilla/supply-chain-agent` (this project, tag `pre-consolidation`) | Fixing shipment problems | Packaging, the setup and check commands, customer and user scoping, Atlas search with automatic embeddings and reranking |
| `alxmancilla/Supply_Chain_Resolution_Agent` | Picking carriers for faster shipping | The step-by-step agent graph, parallel lookups, failure notes, answer checks with retries, the carrier routes, managed rules, quality checks |
| `alxmancilla/Supply_Chain_Reorder_Agent` | Buying more stock on its own | The worker that watches for alerts, locks, model failure handling, order checks, auto-approval, safe order creation, size limits and a record of facts used, daily use history, the simulator, Kafka |
| `alxmancilla/Returns_Management_Agent` | Handling returns and recalls | The returns steps, fixed return answers, instruction files, rule rewards, supplier scores, the FastAPI service, metrics, CI |

## Decisions

1. **Agent framework:** every agent is a LangGraph graph. We removed Deep Agents.
2. **Embeddings:** Atlas creates all embeddings (`autoEmbed`). Our code never creates them. To find near-copies,
   we search for the new text and look at the match score.
3. **Cluster:** we use a dedicated Atlas cluster with MongoDB 8.x. The free tier's limit of 3 search indexes
   no longer applies.
4. **Topic:** everything is about distributing medicines and medical supplies.
   - The old freight demo now picks carriers for faster shipping.
   - The old store returns demo now handles returns and recalls of medicines and supplies.
5. **API:** the FastAPI service is the one way in. The UI, MCP server, and commands all use the same code.
   The UI talks to the API over HTTP.
6. **History:** we started fresh in this project, with new commits on top of the tag `pre-consolidation`.
   - The other three projects will be deleted from GitHub.
   - Full backups are saved as git bundles in the `_repo_backups/` folder next to this project. They keep every
     branch and tag. To restore one, run `git clone <name>.bundle`.

## Where the code lives

```
src/supply_chain_agent/
├── core/        shared code: settings, database, AI model access, search, memory, rules,
│                approvals, locks, size limits, step timing, logs, instructions, setup
├── domain/      product and supplier terms, sample data, carrier route queries
├── agents/
│   ├── base.py, registry.py   run one request; find the agent to continue after approval
│   ├── resolution/   chat helper: shipment problems, faster or different carriers, transfers, rules
│   ├── reorder/      buys stock when alerts come in; worker; suggests supplier rules
│   └── returns/      returns steps, feedback, supplier scores, questions, root causes
├── services.py  actions used by the API, MCP server, and commands
├── api/         FastAPI service, with metrics and API key checks
├── mcp_server.py MCP tools (official `mcp` 2.x package)
├── streaming/   simulator and Kafka reader
├── ui/          Streamlit UI (talks to the API)
├── evals/       offline quality checks
└── cli.py       commands
```

## How the result differs from the first plan

- **Setting names did not change.** We kept `MONGODB_URI`, `LLM_*`, `REALM_ID`, and the rest, so old `.env` files
  still work. We removed `AGENT_ID`. Each agent now has a fixed name: `resolution`, `reorder`, or `returns`.
- **Memory and rules use Atlas embeddings too**, not only documents. Facts, past events, and recent decisions
  share one collection and one search index. This keeps the total at 6 search indexes.
- **All database code is synchronous.** We dropped the async code from the Reorder and Returns projects.
- **We dropped Gradio.** The returns screens are now pages in the Streamlit UI.
- **The Reorder agent collects facts with fixed steps.** It no longer lets the model choose tools. The model
  writes the order, and fixed checks confirm it.
- **We changed the sample data** so the demo works. MED-3017 at Dallas now needs a smaller order. An order that
  only covers the shortfall costs about $4,400, which is under the $5,000 auto-approve limit.

## Shared flows

**Rules:** one collection and one flow for all agents.

```
proposed  ← from a planner ("going forward…"), from repeated orders, or from returns feedback
   ↓ a person approves (approvals list)
active    → found by meaning, ranked higher when the weight is higher
   ↓ feedback on results
weight goes up or down
```

**Approvals:** one collection for all agents: `pending → approved or rejected → done`.
The agent creates the approval and pauses. When a person decides at `POST /approvals/{id}/decision`,
the right agent continues from where it stopped.

## Bugs we fixed along the way

- **supply-chain-agent**
  - Drafts were marked "pending" only after they were approved, and rejections were not saved. Now each
    approval has a clear, saved status.
  - The UI could show an old draft from another chat. Now the approval card comes from the current request.
- **Resolution**
  - Values from one request leaked into the next. Now each request starts clean.
  - It fetched extra search results even when reranking was off.
  - The shared code depended on agent code.
  - Documents and carrier data disagreed. We rewrote the sample data so they match.
  - Saved progress grew forever. Now old progress expires.
- **Reorder**
  - It read secrets when the code was loaded.
  - Some background saves were never checked.
  - Stock updates could overwrite each other. Now they use safe, single-step updates.
  - The reset button had no guard. Now it needs the API key and a confirmation.
  - A folder named `kafka/` hid the real Kafka package.
- **Returns**
  - Dates were saved as text. This broke the fraud check and the root-cause report.
  - Rule weights were ignored when finding rules.
  - Rules written by the AI model were used without review.
  - Demo data was deleted after 90 days.
  - Escalation events were saved twice.
  - Feedback notes never reached the step that judges the decision.
  - A folder named `mcp/` hid the real MCP package.

## Progress

| Step | Status |
|---|---|
| 1. Tag and branch (`pre-consolidation`, `consolidation`) | done |
| 2. Project setup and CI | done |
| 3. Shared code (`core/`) | done |
| 4. Business data, sample data, indexes | done |
| 5. Resolution agent | done |
| 6. Reorder agent, worker, simulator, Kafka reader | done |
| 7. Returns agent, feedback, questions, root causes | done |
| 8. API, MCP server, UI, commands, Docker | done |
| 9. Quality checks and docs | done |
| 10. Delete the older projects from GitHub | waiting. Backups exist. The GitHub token needs one more permission: run `gh auth refresh -h github.com -s delete_repo`. |

## Status

All of the work is on the `consolidation` branch.

- **Offline checks pass:** 71 tests (including every UI page), the linter, and all three quality checks
  score 1.0 against `src/supply_chain_agent/evals/baseline.json`.
- **Tested on the real Atlas cluster** (MongoDB 9.0.9) with the real AI model on Dec 23, 2026:
  - `validate` built everything on the first try: collections, 34 indexes, sample data, and all 6 search indexes.
  - Document search used the full hybrid + rerank path. Memory, rule, and returns search found the right items.
  - All three agents worked end to end, including approvals through the shared list and the database
    transaction for new orders. A Resolution request took about 24 seconds, mostly waiting on the AI model.
  - The API and all UI pages worked against the live database.

### Problems found in live testing (fixed)

- **Rules were shown without saying when they apply.** The rule's `pattern` was left out of the prompt, so the
  model followed conditional rules all the time. For example, it sent a normal return to a person because of
  the "three or more returns" rule. Prompts now say "ONLY WHEN: …" for each rule.
- **The model misjudged the frequent-returner count.** The facts now state the result plainly
  (`frequent_returner=YES` or `NO`), and the instructions say this check is already done.
- **New memories were not found right away.** Atlas takes about 20 seconds to index a new memory, so an exact
  repeat written in that time was saved twice. Memory now checks for the exact same text first.
- **Five UI pages crashed when drawing tables.** The offline tests did not render the UI. A new test now
  renders every page.

### Still to do

- **Stop duplicate alerts.** Two alerts for the same item can still be created at the same moment. Fix it with an
  `active` field and a unique index on customer, product, and warehouse.
- **Supplier search.** Add a keyword-only search so the Reorder agent can search suppliers.
- **Move fixed numbers into settings:** the returns limits (frequent returner, the $25 no-return credit, the
  defect rate that counts as a quality problem) and the worker and simulator timings.
- **Filter the supplier lookup in root-cause reports inside the database.** Today the customer filter runs in
  Python, because the fake test database cannot run that kind of lookup.
- **Add AI-based scoring of live answers** from `agent_runs`, like the old Resolution project had.
