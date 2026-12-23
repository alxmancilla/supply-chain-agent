# Consolidation Plan

Consolidates four demos into this repository:

| Source repo | Role in the unified story | What was kept |
|---|---|---|
| `alxmancilla/supply-chain-agent` (this repo, tag `pre-consolidation`) | Deliver: shipment exception resolution | uv/`src` packaging, `validate`/`doctor` bootstrap, realm/agent/user scoping, Atlas `autoEmbed` + native `$rerank` with fallback |
| `alxmancilla/Supply_Chain_Resolution_Agent` | Deliver: carrier selection for expedites | Explicit LangGraph graph (intent routing, fan-out retrieval, evidence reflection), per-node resilience + `degraded` markers, structured-output retry, carrier/lane knowledge graph, governed procedural rules, evals |
| `alxmancilla/Supply_Chain_Reorder_Agent` | Plan/Source: autonomous replenishment | Change-stream worker, atomic alert claim + resource locks, circuit breaker in MongoDB, guardrails with retry, auto-approve policy, transactional idempotent side effects, context budget + manifest, time-series consumption, simulator + Kafka bridge |
| `alxmancilla/Returns_Management_Agent` | Return: returns and recalls | classify → triage → disposition pipeline, deterministic disposition fast paths, markdown prompt harness, rule reward loop, supplier scorecards, FastAPI service, Prometheus metrics, CI |

## Decisions

1. **Agent framework:** LangGraph `StateGraph` for every agent. Deep Agents is removed.
2. **Embeddings:** Atlas Vector Search `autoEmbed` everywhere. No client-side embedding code. Similarity-based dedup uses the `$vectorSearch` score of the new text against stored documents.
3. **Cluster:** dedicated Atlas cluster (MongoDB 8.x). The free-tier 3-index limit no longer applies.
4. **Domain:** everything is healthcare distribution. Meridian freight becomes carrier selection for expedites; retail returns become pharma/med-surg returns and recalls.
5. **API:** FastAPI is the single entry point. Streamlit, MCP and CLI call the same service layer; Streamlit calls it over HTTP.
6. **History:** start fresh in this repo (single commit on top of tag `pre-consolidation`). The other three
   repositories are deleted after consolidation. Full mirror backups are kept as git bundles in the
   `_repo_backups/` folder next to this repository (all branches and tags; restore with `git clone <name>.bundle`).

## Layout (as implemented)

```
src/supply_chain_agent/
├── core/        settings, db, llm (fallback + structured retry + circuit breaker), retrieval
│                (autoEmbed vector / $rankFusion hybrid / $rerank with fallbacks), memory, procedures
│                (single rule lifecycle), approvals, locks, context (budget + manifest), graphing
│                (reset reducers, timing, failure isolation), observability, prompts, bootstrap
│                (collections, indexes, doctor, validate), runtime
├── domain/      healthcare vocabulary (model.py), seed data, carrier/lane graph queries
├── agents/
│   ├── base.py, registry.py   common turn execution; agent id → resume() for the inbox
│   ├── resolution/   chat copilot: shipment exceptions, expedite / carrier switch / transfer, standing rules
│   ├── reorder/      event-driven replenishment, change-stream worker, rule extractor
│   └── returns/      returns pipeline, feedback loop, scorecards, Q&A, root-cause analysis
├── services.py  cross-agent operations shared by API, MCP and CLI
├── api/         FastAPI app (+ /metrics, API-key auth)
├── mcp_server.py MCP tools (official `mcp` 2.x SDK, `MCPServer`)
├── streaming/   simulator, Kafka bridge
├── ui/          Streamlit multipage app (HTTP client of the API)
├── evals/       offline eval runner, datasets, baseline
└── cli.py       Typer CLI
```

## Where the implementation differs from the plan

- **Environment variables stay unprefixed** (`MONGODB_URI`, `LLM_*`, `REALM_ID`, …) so existing `.env` files keep
  working. `AGENT_ID` is gone: each agent has a fixed id (`resolution`, `reorder`, `returns`).
- **autoEmbed is used for memory and rules too**, not only the corpus. Dedup and consolidation compare text through
  `$vectorSearch` scores instead of client-side vectors. Semantic, episodic and short-term memory share one
  collection and index, which keeps the total at 6 search indexes.
- **Synchronous PyMongo everywhere.** Motor and async nodes from the Reorder and Returns repos are dropped. FastAPI
  runs sync handlers in its thread pool.
- **Gradio is dropped.** The Returns UI is now pages of the Streamlit app.
- **Retrieval is deterministic.** The Reorder agent's ReAct tool loop was replaced by deterministic context
  gathering. The LLM drafts, and guardrails validate.
- **The seed changed** to make the demo story hold: MED-3017 @ DC-TX has reorder point 1,200, so a gap-only order
  (≈$4.4k) is under the $5,000 auto-approve limit.

## Phase status

| Phase | Status |
|---|---|
| 1. Tag and branch (`pre-consolidation`, `consolidation`) | done |
| 2. Skeleton, pyproject, CI | done |
| 3. `core/` | done |
| 4. Domain model, seed, indexes | done |
| 5. Resolution agent | done |
| 6. Reorder agent, worker, simulator, Kafka bridge | done |
| 7. Returns agent, feedback, Q&A, RCA | done |
| 8. API, MCP, Streamlit, CLI, Docker | done |
| 9. Evals and docs | done |
| 9. Delete the old repositories | pending. Backups exist; the GitHub token needs the `delete_repo` scope (`gh auth refresh -h github.com -s delete_repo`) |

## Shared lifecycles

**Rules (procedural memory)** — one collection, one lifecycle for all agents:

```
proposed  ← user "going forward…" (resolution) | pattern extractor (reorder) | evaluation (returns)
   ↓ human approval (approvals inbox)
active    → retrieved by vector relevance, boosted by weight
   ↓ outcome feedback
weight ±
```

**Approvals** — one `approvals` collection: `pending → approved | rejected → executed`.
Graph nodes create the approval idempotently, then `interrupt()`. The API resumes the right
agent thread from `POST /approvals/{id}/decision`.

## Bugs fixed during consolidation

- **supply-chain-agent:**
  - Drafts were saved as `pending_approval` after approval, and rejections were not recorded. Approvals now
    follow a recorded lifecycle.
  - The UI showed stale drafts from other threads. Approval cards now come from the turn's own interrupt.
- **Resolution:**
  - Per-turn state leaked across turns. Reset reducers fix it.
  - It always over-fetched for rerank, even with rerank disabled.
  - `core` imported `agent`.
  - The corpus and knowledge graph contradicted each other; the seed was rewritten to be consistent.
  - Checkpoints grew without limit; there is now a TTL.
- **Reorder:**
  - Secrets were read at import time.
  - Background writes were never awaited.
  - Stock updates did a non-atomic read-modify-write; they are now guarded `$inc`.
  - The destructive Reset was unguarded. It now sits behind the API key and a confirmation.
  - `kafka/` shadowed the PyPI package.
- **Returns:**
  - String dates broke the fraud check and RCA.
  - Rule weights were ignored in retrieval.
  - LLM-written rules were injected without review.
  - A 90-day TTL deleted demo data.
  - Escalation events were duplicated.
  - Feedback notes never reached the evaluator.
  - `mcp/` shadowed the SDK.

## Status

Implemented on branch `consolidation`.
- **Offline checks:** 63 tests pass, ruff is clean, and all three eval suites score 1.0 against
  `src/supply_chain_agent/evals/baseline.json`.
- **Not yet verified against a live Atlas cluster.** Run `supply-chain-agent validate` on the dedicated cluster
  before the first demo, then walk through [DEMO.md](../DEMO.md).

### Follow-ups
- Close the duplicate-alert race in `insert_alert` (check-then-insert). Add an `active` flag with a
  partial unique index on `(realm_id, product_id, dc_id)`.
- Add a text-only `$search` variant to `core/retrieval.py` so the Reorder agent can use `suppliers_text`.
- Move the hard-coded returns thresholds (frequent returner, $25 credit-without-return, CAPA defect rate)
  and the worker/simulator intervals into `Settings`.
- Realm-scope the supplier `$lookup` in returns root-cause analysis with a pipeline `$lookup`.
  Today the realm filter runs in Python because mongomock lacks `let`.
- Add live-traffic LLM judges (faithfulness, relevance) reading from `agent_runs`, as in the old Resolution repo.

