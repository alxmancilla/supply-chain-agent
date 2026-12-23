# Healthcare Distribution Agents — LangGraph + MongoDB Atlas

Three production-style agents for a healthcare distributor. They share **one MongoDB Atlas cluster**,
**one memory and rule lifecycle**, and **one human approvals inbox**.

| Agent | Triggered by | What it does |
|---|---|---|
| **Resolution** (`agents/resolution`) | Planner chat | Resolves inbound shipment exceptions (late shipments, manufacturer allocations, cold-chain temperature holds) with expedites, carrier switches and inter-DC transfers. Also captures standing rules. |
| **Reorder** (`agents/reorder`) | Change stream on `reorder_alerts` | Drafts purchase orders from eligible (FDA-registered where required) suppliers, enforces guardrails, auto-approves small high-confidence orders and asks procurement for the rest. |
| **Returns** (`agents/returns`) | API / UI submission | Classifies, triages and routes returns and recalls: return to stock, quarantine, return to manufacturer, reverse-distributor destruction, or credit without return. Learns from outcome feedback. |

**The loop closes through data:**
- Return outcomes update **supplier scorecards**, which the Reorder agent reads when it picks a supplier.
- Outcome feedback adjusts the **weights of the rules** that every agent retrieves.

> This repository consolidates four earlier demos; see [Where things came from](#where-things-came-from)
> and [docs/CONSOLIDATION_PLAN.md](docs/CONSOLIDATION_PLAN.md).

## Architecture

```
 Streamlit UI ──HTTP──▶ FastAPI service ◀── MCP server (stdio / streamable-http)
                        │   /resolution  /reorder  /returns  /approvals  /metrics
        ┌───────────────┼──────────────────────┐
        ▼               ▼                      ▼
 Resolution graph   Reorder graph ◀─ worker ◀─ change stream ◀─ simulator / Kafka bridge
        │               │                      │
        ▼               ▼                      ▼            LangGraph StateGraphs,
 ┌──────────────────────── MongoDB Atlas ────────────────┐  checkpoints in MongoDBSaver
 │ operational   products, suppliers (+ scorecards),     │
 │               inventory, consumption_history (TS),    │
 │               purchase_orders, shipments, returns     │
 │ carrier graph carriers, lanes, carrier_lanes          │
 │ knowledge     knowledge_corpus (autoEmbed + $search)  │
 │ memory        memories (semantic/episodic/short-term) │
 │ rules         procedures (proposed → active, weight)  │
 │ control       approvals, agent_runs, resource_locks,  │
 │               agent_state, dead_letters, checkpoints  │
 └───────────────────────────────────────────────────────┘
```

### How a turn works

1. **Route.**
   - Resolution classifies intent with regex rules first and only calls the LLM if none match.
   - Reorder starts from the alert.
   - Returns starts by classifying the return reason.
2. **Gather context in parallel.**
   - Sources: operational lookups, hybrid knowledge search, memories, active rules and the carrier graph.
   - A failing source adds a marker to `degraded` instead of failing the turn.
3. **Generate.** Prompt sections are trimmed to a token budget, and untrusted text is wrapped in delimiters.
4. **Apply deterministic guardrails** on top of the LLM output:
   - only cold-chain certified carriers for refrigerated product;
   - FDA-registered suppliers where required;
   - minimum order quantity and coverage gap;
   - frequent-returner escalation;
   - disposition fast paths that never need the LLM.
5. **Ask for approval.**
   - State-changing actions create an approval and pause the graph with `interrupt()`.
   - `POST /approvals/{id}/decision` resumes the right agent thread from its MongoDB checkpoint.
6. **Execute and remember.**
   - Side effects run once: multi-document transactions, idempotent upserts.
   - Each decision is written to episodic or short-term memory.
   - Every turn is audited in `agent_runs`: latency per node, token usage, degraded markers.

### Shared lifecycles

```
Rules        proposed ── human approval ──▶ active ── outcome feedback ──▶ weight ±
             (user "going forward…", reorder extractor, returns evaluator)

Approvals    pending ──▶ approved | rejected ──▶ executed
```

Only **active** rules are ever injected into prompts, so text an LLM derived from untrusted input
cannot reach a system prompt without a human reviewing it.

### Shared core (`src/supply_chain_agent/core`)

| Module | Responsibility |
|---|---|
| `llm.py` | OpenAI-compatible chat models, including gateway header auth and the Responses API. Optional fallback model. Structured output validated by Pydantic, with retries that feed the error back. Circuit breaker stored in MongoDB. Token usage tracking. |
| `retrieval.py` | autoEmbed `$vectorSearch`, hybrid `$rankFusion` with `$search`, and native `$rerank`. Falls back in this order: hybrid+rerank → vector+rerank → hybrid → vector. |
| `memory.py` | One collection for semantic, episodic and short-term (TTL) memory. Dedup by vector score, a retry queue for failed writes, and LLM consolidation of near-duplicates. |
| `procedures.py` | The governed rule lifecycle. Rules are retrieved by relevance boosted by weight. |
| `approvals.py` | Idempotent approval requests, typed `interrupt()` and resume payloads, and decisions recorded only once. |
| `locks.py` | Distributed lock built from a unique index plus a TTL index, with takeover of expired locks. |
| `context.py` | Token budgets for prompt sections, plus the context manifest stored with each decision. |
| `graphing.py` | Per-turn state reset, node timing and failure isolation. |
| `prompts.py` | Markdown prompt files with fail-closed guardrails, `{{placeholder}}` rendering and untrusted-text delimiters. |
| `bootstrap.py` | Idempotent setup of collections, B-tree/TTL indexes, time series and search indexes, plus the readiness doctor. |
| `runtime.py` | Process-wide wiring: client, checkpointer, stores, and an LLM built on first use. |

## Requirements

- Python 3.12+ and [uv](https://docs.astral.sh/uv/).
- A **dedicated MongoDB Atlas cluster running MongoDB 8.x**. Enable Atlas AI auto-embedding
  (`autoEmbed`) and native `$rerank` for the project.
  - The demo creates **6 Search / Vector Search indexes** (more than the free tier allows).
  - If `$rankFusion` or `$rerank` is unavailable, retrieval falls back automatically. The fallback shows up as a
    `retrieve_knowledge:variant=…` marker in `degraded`.
- An OpenAI-compatible LLM endpoint.

## Quick start

```bash
uv sync
cp .env.example .env                    # set MONGODB_URI and LLM_API_KEY
uv run supply-chain-agent validate      # collections, indexes, seed, search indexes; waits until queryable
uv run supply-chain-agent serve         # API :8000 + reorder worker + UI :8501
```

Open http://localhost:8501 (UI) and http://localhost:8000/docs (OpenAPI). [DEMO.md](DEMO.md) has a
15-minute presenter script.

**Docker:**

```bash
docker compose up --build                    # init (validate) → api, ui, reorder-worker, simulator
docker compose --profile kafka up --build    # + Kafka broker and WMS event bridge
```

## Configuration

All settings come from environment variables or `.env`. See [.env.example](.env.example) for the full list.

| Variable | Default | Purpose |
|---|---|---|
| `MONGODB_URI`, `MONGODB_DB` | –, `supply_chain_agent` | Atlas connection |
| `CHECKPOINT_TTL_SECONDS` | `1209600` (14 days) | TTL on LangGraph checkpoints |
| `REALM_ID`, `USER_ID` | `demo_realm`, `planner_001` | Tenant and actor scoping on every query, memory and index filter |
| `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` | –, OpenAI, `gpt-4.1-mini` | Primary chat model. `*.azure-api.net` gateways use `api-key` header auth and the Responses API automatically. |
| `LLM_FALLBACK_*` | unset | Optional fallback model |
| `GROVE_API_KEY`, `GROVE_BASE_URL`, `GROVE_MODEL` | unset | Legacy gateway variables, used only when `LLM_API_KEY` is unset |
| `ATLAS_EMBEDDING_MODEL`, `ATLAS_RERANK_MODEL` | `voyage-4`, `rerank-2.5-lite` | Atlas AI models |
| `ATLAS_HYBRID_ENABLED`, `ATLAS_NATIVE_RERANK_ENABLED` | `true`, `true` | Retrieval features |
| `RESOLUTION_AUTO_APPROVE_MAX_USD` | `0` | Resolution actions at or below this cost skip approval (0 = always ask) |
| `REORDER_AUTO_APPROVE_MAX_USD` | `5000` | High-confidence purchase orders at or below this cost are auto-approved |
| `REORDER_MAX_REJECTIONS` | `3` | Rejections before an alert is escalated |
| `CONTEXT_TOKEN_BUDGET` | `6000` | Prompt context budget per call |
| `API_KEY` | unset | When set, every route except `/health` and `/metrics` requires `X-API-Key`. The UI sends it too. |
| `API_URL` | `http://localhost:8000` | Where the UI finds the API |
| `LOG_JSON` | `false` | Structured JSON logs |

## CLI

`uv run supply-chain-agent <command>`:

| Command | Purpose |
|---|---|
| `validate [--reset] [--wait-indexes-seconds N]` | Idempotent Atlas setup plus readiness checks. `--reset` restores this realm's demo data. |
| `doctor` | Readiness checks only (never prints secrets) |
| `serve` | Validate, then run the API, the reorder worker and the UI together |
| `api [--port] [--workers]` / `ui [--port]` | Run the API or the UI alone |
| `ask "…" [--thread-id]` | Ask the Resolution agent from the terminal |
| `approvals [--status] [--agent-id]` | List approvals across agents |
| `decide APPROVAL_ID --approve\|--reject [--note]` | Decide an approval; the waiting agent thread resumes |
| `worker` | Reorder worker: change stream, atomic claims, per-SKU locks, stale-alert recovery, memory write retries |
| `simulate [--interval-seconds]` | Inventory consumption and PO delivery simulator |
| `kafka-consume [--bootstrap] [--topic]` | WMS inventory events from Kafka (`uv sync --extra kafka`) |
| `extract-procedures` | Propose supplier rules from repeated approved orders (proposals need approval) |
| `consolidate-memories [--agent-id] [--apply]` | Merge near-duplicate semantic memories (dry run unless `--apply`) |
| `mcp [--transport stdio\|streamable-http]` | MCP server |
| `evals [--update-baseline]` | Offline evals against the committed baseline |

## API

Interactive docs are at `/docs`.

| Area | Routes |
|---|---|
| System | `GET /health`, `GET /ready`, `GET /overview`, `GET /runs`, `GET /agents`, `POST /system/circuit/reset`, `POST /system/reset-demo`, `GET /metrics` |
| Approvals | `GET /approvals?status=&agent_id=`, `GET /approvals/{id}`, `POST /approvals/{id}/decision`, `POST /threads/{thread_id}/resume` |
| Resolution | `POST /resolution/chat`, `GET /shipments`, `GET /carriers/options?lane_id=&weight_lb=&cold_chain=` |
| Reorder | `GET /inventory`, `GET /reorder/alerts`, `POST /reorder/alerts/{id}/process`, `POST /reorder/drain`, `GET /purchase-orders`, `POST /reorder/extract-procedures`, `POST /simulator/tick`, `GET /suppliers` |
| Returns | `POST /returns`, `GET /returns`, `GET /returns/{id}`, `POST /returns/{id}/feedback`, `POST /returns/qa`, `POST /returns/root-cause` |
| Memory | `GET /procedures?agent_id=&status=`, `GET /memories?agent_id=&kind=`, `POST /memories/consolidate` |

Agent turns return a common `TurnResult`:

```json
{"agent_id": "resolution", "thread_id": "res-…", "status": "completed | awaiting_approval | failed",
 "answer": "…", "approval": {"approval_id": "apr-…", "kind": "expedite", "amount_usd": 1805.4, "…": "…"},
 "data": {"…agent-specific: evidence, manifest, proposal, outcome…"},
 "degraded": [], "latency_ms": {"classify": 3.1, "…": 0}, "usage": {"input_tokens": 0, "output_tokens": 0, "calls": 0}}
```

Example:

```bash
curl -s localhost:8000/resolution/chat -H 'content-type: application/json' \
  -d '{"message": "SH-1043 is late. What should we do?", "thread_id": "demo-1"}' | jq '.status, .approval'
curl -s -X POST localhost:8000/approvals/<approval_id>/decision -H 'content-type: application/json' \
  -d '{"approved": true, "decided_by": "ops.director"}' | jq '.approval.status'
```

## MCP

The MCP server uses the official SDK (`mcp` 2.x, `MCPServer`). Its tools are `search_knowledge`, `get_shipment`,
`carrier_options`, `ask_resolution_agent`, `inventory_status`, `submit_return`, `returns_root_cause` and
`list_pending_approvals`. Tools can request approvals but never bypass them. Example client configuration:

```json
{
  "mcpServers": {
    "supply-chain-agent": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/supply-chain-agent", "supply-chain-agent", "mcp"]
    }
  }
}
```

## UI

The Streamlit app is a pure HTTP client of the API. Its pages:
- **Overview**: KPIs, readiness, circuit breaker, demo reset behind a confirmation
- **Resolution copilot**: chat with approval cards and evidence
- **Replenishment**: inventory, alerts, purchase orders and the context packet for each PO
- **Returns**: submit, list and feedback, Q&A, root cause
- **Approvals inbox**: shared by all agents
- **Shipments & carriers**
- **Memory & procedures**

## Project layout

```
src/supply_chain_agent/
├── core/          shared platform (see table above)
├── domain/        healthcare vocabulary, seed data, carrier/lane graph queries
├── agents/
│   ├── base.py        TurnResult, run/resume a turn, run audit
│   ├── registry.py    agent id → resume() for the approvals inbox
│   ├── resolution/    graph, intents, tools, prompts/*.md
│   ├── reorder/       graph, tools (guardrails, policy), service, worker, extractor, alerts, prompts/*.md
│   └── returns/       graph (fast paths), feedback, analytics (scorecards, RCA, Q&A), prompts/*.md
├── services.py    cross-agent operations (approval decisions, overview, readiness)
├── api/app.py     FastAPI service
├── mcp_server.py  MCP tools
├── streaming/     simulator, Kafka bridge
├── ui/            Streamlit app + HTTP client
├── evals/         offline eval runner, datasets, baseline
└── cli.py         Typer CLI
tests/             offline tests (mongomock, in-memory checkpointer, lexical search fake, scripted LLM)
```

Prompts live next to each agent in `prompts/*.md`. `system.md` and `guardrails.md` form the system prompt, and a
missing `guardrails.md` fails closed. Edit them like code; they are reviewed in PRs.

## Development

```bash
uv run pytest -o faulthandler_timeout=120   # 63 offline tests, no Atlas or LLM needed
uv run ruff check src tests
uv run supply-chain-agent evals             # resolution routing, reorder guardrails, returns dispositions
```

**CI** (`.github/workflows/ci.yml`) runs ruff, pytest, the evals and a Docker build. Evals fail with exit code 2
when a score drops more than 0.02 below `src/supply_chain_agent/evals/baseline.json`. Run
`supply-chain-agent evals --update-baseline` only after intentionally changing behaviour.

**Offline test doubles have limits:** mongomock has no sessions, `$lookup` with `let`, or partial indexes.
So tests run with `MONGODB_TRANSACTIONS=false`, and the code avoids those features where it must run offline.
Behaviour that depends on Atlas (search indexes, `$rankFusion`, `$rerank`, change streams, transactions) needs
validating against a real cluster.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `doctor` shows `search_indexes` not queryable | Indexes take a few minutes to build. `validate --wait-indexes-seconds 600`. |
| `degraded: retrieve_knowledge:variant=vector` | `$rankFusion` / `$rerank` not available on the cluster or project. Check the MongoDB version and Atlas AI settings. |
| Index creation fails with an autoEmbed error | Auto-embedding is not enabled for the project, or the model name in `ATLAS_EMBEDDING_MODEL` is not available. |
| API returns 503 "LLM circuit open" | The LLM failed repeatedly. Fix the endpoint, then reset from the Overview page or `POST /system/circuit/reset`. |
| Reorder alerts never process | Is `worker` running? (`serve` starts it.) Without change streams it falls back to polling. |
| UI shows "API unreachable" | Start the API or set `API_URL`. With `API_KEY` set, the UI must have the same value. |

## Where things came from

| Earlier repository | Now |
|---|---|
| `supply-chain-agent` (tag `pre-consolidation`) | uv packaging, `validate`/`doctor`, scoping, autoEmbed + `$rerank` → `core/`, Resolution agent tools |
| `Supply_Chain_Resolution_Agent` | Graph routing, parallel retrieval, degraded markers, structured retry, carrier graph, rules, evals → `agents/resolution`, `core/`, `domain/carriers.py`, `evals/` |
| `Supply_Chain_Reorder_Agent` | Worker, locks, circuit breaker, guardrails, auto-approve policy, transactional POs, context manifest, simulator, Kafka → `agents/reorder`, `streaming/`, `core/` |
| `Returns_Management_Agent` | Returns pipeline, fast paths, prompt files, rule rewards, scorecards, FastAPI, CI → `agents/returns`, `api/`, `core/prompts.py` |

Mirror backups of the three retired repositories are kept as git bundles outside this repo
(`git clone <name>.bundle` restores one).
