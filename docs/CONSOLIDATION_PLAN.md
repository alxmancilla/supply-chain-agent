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
6. **History:** start fresh in this repo. The other three repos are deleted after consolidation (local git bundles are kept as a backup).

## Target layout

```
src/supply_chain_agent/
├── core/        settings, db, llm (fallback + structured retry + circuit breaker), retrieval
│                (vector / $rankFusion hybrid / $rerank), memory, procedures (single rule lifecycle),
│                approvals, locks, context budget + manifest, resilience, observability, prompts loader,
│                bootstrap (indexes, seed, doctor, validate), runtime
├── domain/      schemas, seed data, carrier graph queries
├── agents/
│   ├── resolution/   chat copilot: shipment exceptions, expedite + carrier choice, standing rules
│   ├── reorder/      event-driven replenishment + change-stream worker
│   └── returns/      returns pipeline, feedback loop, Q&A, root-cause analysis
├── services.py  service layer shared by API, MCP and CLI
├── api/         FastAPI app (+ /metrics, API-key auth)
├── mcp_server.py MCP tools (official `mcp` SDK)
├── streaming/   simulator, Kafka bridge
├── ui/          Streamlit multipage app (HTTP client of the API)
└── cli.py       Typer CLI
```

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

- supply-chain-agent: drafts saved as `pending_approval` after approval; rejections not recorded; stale drafts in the UI.
- Resolution: per-turn state leaking across turns; rerank over-fetch; `core` importing `agent`; corpus/KG contradictions.
- Reorder: import-time secrets; unawaited background writes; Reset not role-gated; `kafka/` shadowing the PyPI package.
- Returns: string dates breaking fraud check and RCA; rule weights ignored in retrieval; LLM-written rules injected without review; 90-day TTL deleting demo data; `mcp/` shadowing the SDK.

## Status

Phases 1–9 are implemented on branch `consolidation`. Offline checks: 63 tests, ruff clean, and the
three eval suites at 1.0 against `src/supply_chain_agent/evals/baseline.json`. **Not yet verified
against a live Atlas cluster**: run `supply-chain-agent validate` on the dedicated cluster before the first demo.

### Follow-ups
- Close the duplicate-alert race in `insert_alert` (check-then-insert). Add an `active` flag with a
  partial unique index on `(realm_id, product_id, dc_id)`.
- Add a text-only `$search` variant to `core/retrieval.py` so the Reorder agent can use `suppliers_text`.
- Move the hard-coded returns thresholds (frequent returner, $25 credit-without-return, CAPA defect rate)
  and the worker/simulator intervals into `Settings`.
- Realm-scope the supplier `$lookup` in returns root-cause analysis with a pipeline `$lookup`.
  Today the realm filter runs in Python because mongomock lacks `let`.
- Add live-traffic LLM judges (faithfulness, relevance) reading from `agent_runs`, as in the old Resolution repo.

## Phases

1. Tag and branch (`pre-consolidation`, `consolidation`).
2. Skeleton, pyproject, CI.
3. `core/`.
4. Domain model, seed, indexes.
5. Resolution agent.
6. Reorder agent + worker + simulator.
7. Returns agent + feedback, Q&A, RCA.
8. API, MCP, Streamlit, CLI, Docker.
9. Evals, docs; delete the old repos.
