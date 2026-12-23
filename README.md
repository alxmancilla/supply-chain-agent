# Healthcare Distribution Agents — LangGraph + MongoDB Atlas

Three production-style agents for a healthcare distributor, sharing **one MongoDB Atlas cluster**,
**one memory and rule lifecycle**, and **one human approvals inbox**:

| Agent | Trigger | What it does |
|---|---|---|
| **Resolution** (`agents/resolution`) | Planner chat | Resolves inbound shipment exceptions (late, allocation, temperature hold): expedite, carrier switch, inter-DC transfer, standing rules |
| **Reorder** (`agents/reorder`) | Change stream on reorder alerts | Drafts purchase orders from FDA-registered suppliers with guardrails, auto-approves small high-confidence orders, otherwise asks procurement |
| **Returns** (`agents/returns`) | API / UI submission | Classifies, triages and routes returns and recalls (restock, quarantine, return to manufacturer, reverse distributor), learns from outcomes |

The loop closes through data: return outcomes update **supplier scorecards** that the Reorder agent
uses, and outcome feedback adjusts the **weights of the rules** every agent retrieves.

> This repository consolidates `supply-chain-agent`, `Supply_Chain_Resolution_Agent`,
> `Supply_Chain_Reorder_Agent` and `Returns_Management_Agent`. See
> [docs/CONSOLIDATION_PLAN.md](docs/CONSOLIDATION_PLAN.md).

## Architecture

```
Streamlit UI ──HTTP──▶ FastAPI (/resolution, /reorder, /returns, /approvals, /metrics) ◀── MCP server
                              │
              ┌───────────────┼──────────────────┐
              ▼               ▼                  ▼
      Resolution graph   Reorder graph      Returns graph        (LangGraph StateGraphs,
              │               ▲                  │                 MongoDBSaver checkpoints)
              │   change stream│ ◀── simulator / Kafka bridge
              ▼               │                  ▼
   ┌─────────────────────── MongoDB Atlas ─────────────────────────────────────┐
   │ operational: products, suppliers(+scorecards), inventory, consumption (TS), │
   │   purchase_orders, shipments, carriers/lanes/carrier_lanes (graph), returns │
   │ knowledge_corpus  — autoEmbed $vectorSearch + $search → $rankFusion → $rerank│
   │ memories          — semantic / episodic / short-term (TTL), autoEmbed        │
   │ procedures        — proposed → approved → active, weighted by outcomes       │
   │ approvals         — pending → approved | rejected → executed                 │
   │ checkpoints, agent_runs, resource_locks (TTL), agent_state, dead_letters     │
   └────────────────────────────────────────────────────────────────────────────┘
```

**Atlas features used:** Vector Search with **autoEmbed** (no client-side embeddings), Atlas Search,
hybrid `$rankFusion`, native `$rerank`, `$graphLookup`, time-series collections, change streams,
multi-document transactions, TTL indexes, unique-index locks.

### Shared core (`src/supply_chain_agent/core`)

- **llm.py**: OpenAI-compatible models, including gateway header auth and the Responses API.
  - An optional fallback model.
  - Structured output parsed from JSON and validated with Pydantic, with automatic retries when the output is invalid.
  - A circuit breaker whose state is stored in MongoDB, so every process sees it.
- **retrieval.py**: hybrid search, then rerank, then vector-only. Each step falls back gracefully if the previous one fails, and the agent reports which variant it used.
- **memory.py**: semantic, episodic and short-term memory in one collection.
  - Dedup uses the `$vectorSearch` score.
  - Failed writes go to a retry queue.
  - Near-duplicate memories can be consolidated into one.
- **procedures.py**: one governed lifecycle for rules. Only active rules are ever injected into prompts.
- **approvals.py**: idempotent approval requests and typed `interrupt()` payloads. Each decision is recorded once.
- **locks.py**, **context.py** (token budget and context manifest), **graphing.py** (per-turn state reset, node timing, failure isolation), **prompts.py** (markdown prompt files with fail-closed guardrails).

## Quick start

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/) and a **dedicated Atlas cluster (MongoDB 8.x)**
with Atlas AI auto-embedding and native rerank enabled.

```bash
uv sync
cp .env.example .env              # set MONGODB_URI and LLM_API_KEY
uv run supply-chain-agent validate  # collections, indexes, seed, search indexes (waits until queryable)
uv run supply-chain-agent serve     # API :8000 + reorder worker + UI :8501
```

Or with Docker: `docker compose up --build` (add `--profile kafka` for the Kafka WMS bridge).

## CLI

| Command | Purpose |
|---|---|
| `validate [--reset]` | Idempotent Atlas setup + readiness; `--reset` restores demo data |
| `doctor` | Readiness checks (never prints secrets) |
| `api` / `ui` / `serve` | Run the API, the UI, or everything |
| `ask "…"` | Ask the resolution agent |
| `approvals` / `decide ID --approve\|--reject` | Work the approvals inbox |
| `worker` | Reorder worker (change stream, locks, stale-alert recovery, memory retries) |
| `simulate` | Consumption / delivery simulator |
| `kafka-consume` | WMS inventory events from Kafka (`uv sync --extra kafka`) |
| `extract-procedures` | Propose supplier rules from repeated approvals |
| `consolidate-memories [--apply]` | Merge near-duplicate memories |
| `mcp [--transport streamable-http]` | MCP server |
| `evals` | Offline evals against the committed baseline |

## API

OpenAPI docs at `http://localhost:8000/docs`. When `API_KEY` is set, all routes except `/health`
and `/metrics` require `X-API-Key`. Key routes:

- `POST /resolution/chat`
- `POST /returns`, `POST /returns/{id}/feedback`, `POST /returns/qa`, `POST /returns/root-cause`
- `GET /reorder/alerts`, `POST /reorder/alerts/{id}/process`, `GET /purchase-orders`, `GET /inventory`
- `GET /approvals`, `POST /approvals/{id}/decision` (resumes the waiting agent thread)
- `GET /procedures`, `GET /memories`, `GET /overview`, `GET /ready`, `GET /metrics`

## Development

```bash
uv run pytest            # offline: mongomock + in-memory checkpointer + scripted LLM
uv run ruff check src tests
uv run supply-chain-agent evals
```

See [DEMO.md](DEMO.md) for the presenter script.
