# Healthcare Distribution Agents (LangGraph + MongoDB Atlas)

This project has three AI agents for a company that distributes medicines and medical supplies.
All three agents use the same MongoDB Atlas database. They share memory, rules, and one list of
items that need a person's approval.

| Agent | What starts it | What it does |
|---|---|---|
| **Resolution** (`agents/resolution`) | A planner sends a chat message | Helps when a shipment is late, short, or too warm. It can suggest a faster carrier, a different carrier, or moving stock from another warehouse. It can also save a new rule that the planner gives it. |
| **Reorder** (`agents/reorder`) | Stock falls too low (a new alert in the database) | Writes a purchase order. It picks a supplier that is allowed to sell the product. Small, clear orders are approved on their own. Other orders go to a person. |
| **Returns** (`agents/returns`) | Someone submits a return | Decides what to do with returned or recalled items: put back on the shelf, hold for checks, send back to the maker, destroy, or give credit with no return. It learns from feedback. |

The agents help each other through the data:

- When returns show that a supplier sends bad products, that supplier's score goes down. The
  Reorder agent sees the lower score when it picks a supplier.
- When a person says a decision was right or wrong, the rules behind that decision get more or
  less weight. All agents use these weights.

> This project joins four older projects into one. See [Where things came from](#where-things-came-from)
> and [docs/CONSOLIDATION_PLAN.md](docs/CONSOLIDATION_PLAN.md).

## How it fits together

```
 Streamlit UI ──HTTP──▶ FastAPI service ◀── MCP server
                        │   /resolution  /reorder  /returns  /approvals  /metrics
        ┌───────────────┼──────────────────────┐
        ▼               ▼                      ▼
 Resolution agent   Reorder agent ◀─ worker ◀─ database change feed ◀─ simulator / Kafka
        │               │                      │
        ▼               ▼                      ▼            Each agent is a LangGraph graph.
 ┌──────────────────────── MongoDB Atlas ────────────────┐  Its progress is saved in MongoDB.
 │ business data  products, suppliers (+ scores),        │
 │                stock, daily use, purchase orders,     │
 │                shipments, returns                     │
 │ carriers       carriers, routes, which carrier serves │
 │                which route                            │
 │ documents      policies, contracts, route guides      │
 │ memory         facts, past events, recent decisions   │
 │ rules          proposed → active, with a weight       │
 │ control        approvals, run logs, locks, errors     │
 └───────────────────────────────────────────────────────┘
```

### What happens on each request

1. **Understand the request.** The Resolution agent first uses simple word rules to tell what the
   planner wants. It asks the AI model only if those rules do not match. The Reorder agent starts
   from the alert. The Returns agent starts by sorting the return reason into a type.
2. **Collect facts at the same time.** The agent looks up business data, searches documents,
   reads memory, reads active rules, and checks carriers, all in parallel. If one lookup fails, the
   agent keeps going and notes the problem in a `degraded` list.
3. **Ask the AI model.** The agent sends only the most useful facts, within a size limit. Text from
   customers or stored records is marked so the model treats it as data, not as instructions.
4. **Check the answer with fixed rules.** For example:
   - Cold products may only go with carriers that can keep them cold.
   - Medicines, cold products, and lab tests may only be bought from FDA-registered suppliers.
   - An order must be at least the supplier's minimum, and big enough to cover the shortfall.
   - A customer with many recent returns goes to a person.
   - Some return cases always get the same answer, so the AI model is not needed.
5. **Ask a person.** If an action changes real data, the agent creates an approval and pauses.
   When a person approves or rejects it, the agent picks up where it stopped.
6. **Act and remember.** The change is made once, even if a step runs again. The agent saves what
   happened to memory. Every request is logged with its timing, AI usage, and any problems.

### Rules and approvals

```
Rules        proposed ── a person approves ──▶ active ── feedback ──▶ weight goes up or down
             (from a planner, from repeated orders, or from returns feedback)

Approvals    pending ──▶ approved or rejected ──▶ done
```

The agents only use **active** rules. A rule written by the AI model cannot affect the agents until
a person approves it. This stops harmful text from sneaking into the agents' instructions.

### Shared code (`src/supply_chain_agent/core`)

| File | What it does |
|---|---|
| `llm.py` | Talks to the AI model. Can switch to a backup model. Checks that answers have the right shape and asks again if not. Stops calling the model for a while after many failures. Counts tokens. |
| `retrieval.py` | Searches documents by meaning and by keywords, then re-orders the results. If the database does not support a step, it tries a simpler search. |
| `memory.py` | Stores facts, past events, and recent decisions in one place. Skips near-copies. Retries failed saves. Can merge similar memories. |
| `procedures.py` | Stores rules and moves them from proposed to active. Finds rules that match a situation. |
| `approvals.py` | Creates approvals, pauses the agent, and records each decision once. |
| `locks.py` | Makes sure only one worker handles the same item at a time. |
| `context.py` | Keeps the facts sent to the model under a size limit. Records which facts were used. |
| `graphing.py` | Clears old values at the start of each request. Times each step. Keeps one failed step from stopping the whole request. |
| `prompts.py` | Loads the instructions for each agent from markdown files. |
| `bootstrap.py` | Sets up the database: collections, indexes, search indexes, and sample data. Checks that all is ready. |
| `runtime.py` | Creates the shared database connection and tools once per process. |

## What you need

- Python 3.12 or newer, and [uv](https://docs.astral.sh/uv/).
- A **dedicated MongoDB Atlas cluster with MongoDB 9.0** (`$rerank` needs 9.0). Turn on Atlas AI automatic embeddings and
  reranking for the project. The demo creates **6 search indexes**. This is more than the free tier allows.
  If some search features are missing, the agents use simpler searches and note it in `degraded`.
- An AI model endpoint that works like the OpenAI API.

## Get started

```bash
uv sync
cp .env.example .env                    # add MONGODB_URI and LLM_API_KEY
uv run supply-chain-agent validate      # set up the database and wait until search is ready
uv run supply-chain-agent serve         # start the API (port 8000), the reorder worker, and the UI (port 8501)
```

Open http://localhost:8501 for the UI and http://localhost:8000/docs for the API docs.
[DEMO.md](DEMO.md) has a 15-minute demo script.

**With Docker:**

```bash
docker compose up --build                    # setup, then API, UI, reorder worker, simulator
docker compose --profile kafka up --build    # also start Kafka and the Kafka reader
```

## Settings

Put settings in environment variables or in `.env`. [.env.example](.env.example) lists them all.

| Setting | Default | What it does |
|---|---|---|
| `MONGODB_URI`, `MONGODB_DB` | –, `supply_chain_agent` | Where the database is |
| `CHECKPOINT_TTL_SECONDS` | `1209600` (14 days) | How long saved agent progress is kept |
| `REALM_ID`, `USER_ID` | `demo_realm`, `planner_001` | Which customer and user the data belongs to. Every query uses them. |
| `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` | –, OpenAI, `gpt-4.1-mini` | The main AI model. Gateways at `*.azure-api.net` are set up for you. |
| `LLM_FALLBACK_*` | not set | A backup AI model |
| `GROVE_API_KEY`, `GROVE_BASE_URL`, `GROVE_MODEL` | not set | Old setting names. Used only when `LLM_API_KEY` is not set. |
| `ATLAS_EMBEDDING_MODEL`, `ATLAS_RERANK_MODEL` | `voyage-4`, `rerank-2.5-lite` | Atlas AI models for search |
| `ATLAS_HYBRID_ENABLED`, `ATLAS_NATIVE_RERANK_ENABLED` | `true`, `true` | Turn search features on or off |
| `RESOLUTION_AUTO_APPROVE_MAX_USD` | `0` | Resolution actions at or below this cost need no approval. 0 means always ask. |
| `APPROVAL_TTL_SECONDS` | `604800` (7 days) | An approval nobody decides in this time expires, and its reorder alert goes to a person. Must be shorter than `CHECKPOINT_TTL_SECONDS`. |
| `REORDER_AUTO_APPROVE_MAX_USD` | `5000` | Orders at or below this cost are approved on their own, but only from a supplier that has supplied the product before, at a price no more than 5% above the last order, and with every context source read. The model's confidence never decides this. |
| `REORDER_MAX_REJECTIONS` | `3` | After this many rejections, an alert goes to a person |
| `CONTEXT_TOKEN_BUDGET` | `6000` | Size limit for the facts sent to the model |
| `API_KEY` | not set | If set, every API call except `/health` and `/metrics` must send it in `X-API-Key`. The UI sends it too. |
| `API_URL` | `http://localhost:8000` | Where the UI finds the API |
| `LOG_JSON` | `false` | Write logs as JSON |

## Commands

Run `uv run supply-chain-agent <command>`:

| Command | What it does |
|---|---|
| `validate [--reset] [--wait-indexes-seconds N]` | Sets up the database and checks it. `--reset` puts the demo data back. |
| `doctor` | Only checks that everything is ready. Never prints secrets. |
| `serve` | Runs `validate`, then starts the API, the reorder worker, and the UI |
| `api [--port] [--workers]` / `ui [--port]` | Starts only the API or only the UI |
| `ask "…" [--thread-id]` | Asks the Resolution agent a question |
| `approvals [--status] [--agent-id]` | Lists approvals |
| `decide APPROVAL_ID --approve\|--reject [--note]` | Approves or rejects. The paused agent then continues. |
| `worker` | Runs the reorder worker. It watches for new alerts and handles each one once. |
| `simulate [--interval-seconds]` | Uses up stock and delivers orders over time |
| `kafka-consume [--bootstrap] [--topic]` | Reads stock events from Kafka. Install with `uv sync --extra kafka`. |
| `extract-procedures` | Suggests supplier rules from orders that were approved many times. A person must approve them. |
| `consolidate-memories [--agent-id] [--apply]` | Merges similar memories. Shows a preview unless you add `--apply`. |
| `mcp [--transport stdio\|streamable-http]` | Starts the MCP server |
| `evals [--update-baseline]` | Runs the offline quality checks |

## API

The full, live API docs are at `/docs`.

| Area | Routes |
|---|---|
| System | `GET /health`, `GET /ready`, `GET /overview`, `GET /runs`, `GET /agents`, `POST /system/circuit/reset`, `POST /system/reset-demo`, `GET /metrics` |
| Approvals | `GET /approvals?status=&agent_id=`, `GET /approvals/{id}`, `POST /approvals/{id}/decision`, `POST /threads/{thread_id}/resume` |
| Resolution | `POST /resolution/chat`, `GET /shipments`, `GET /carriers/options?lane_id=&weight_lb=&cold_chain=` |
| Reorder | `GET /inventory`, `GET /reorder/alerts`, `POST /reorder/alerts/{id}/process`, `POST /reorder/drain`, `GET /purchase-orders`, `POST /reorder/extract-procedures`, `POST /simulator/tick`, `GET /suppliers` |
| Returns | `POST /returns`, `GET /returns`, `GET /returns/{id}`, `POST /returns/{id}/feedback`, `POST /returns/qa`, `POST /returns/root-cause` |
| Memory | `GET /procedures?agent_id=&status=`, `GET /memories?agent_id=&kind=`, `POST /memories/consolidate` |

Every agent answer has the same shape:

```json
{"agent_id": "resolution", "thread_id": "res-…", "status": "completed | awaiting_approval | failed",
 "answer": "…", "approval": {"approval_id": "apr-…", "kind": "expedite", "amount_usd": 1805.4, "…": "…"},
 "data": {"…details that depend on the agent…"},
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

The MCP server lets other AI tools use this project. It offers these tools: `search_knowledge`,
`get_shipment`, `carrier_options`, `ask_resolution_agent`, `inventory_status`, `submit_return`,
`returns_root_cause`, and `list_pending_approvals`. These tools can ask for approval, but they can
never skip it. Example setup for an MCP client:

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

The Streamlit UI only talks to the API. It never reads the database directly. Pages:

- **Overview**: key numbers, setup checks, and a button to reset the demo data
- **Resolution copilot**: chat, approval cards, and the facts behind each answer
- **Replenishment**: stock, alerts, purchase orders, and what the agent saw for each order
- **Returns**: submit returns, give feedback, ask questions, and find root causes
- **Approvals**: one list for all agents
- **Shipments & carriers**
- **Memory & procedures**

## Where the code lives

```
src/supply_chain_agent/
├── core/          shared code (see the table above)
├── domain/        product and supplier terms, sample data, carrier route queries
├── agents/
│   ├── base.py        runs one agent request and logs it
│   ├── registry.py    finds the right agent to continue after an approval
│   ├── resolution/    the Resolution agent and its instructions (prompts/*.md)
│   ├── reorder/       the Reorder agent, its checks, its worker, and its instructions
│   └── returns/       the Returns agent, supplier scores, reports, and its instructions
├── services.py    actions used by the API, MCP server, and commands
├── api/app.py     the FastAPI service
├── mcp_server.py  the MCP tools
├── streaming/     the simulator and the Kafka reader
├── ui/            the Streamlit UI
├── evals/         the offline quality checks
└── cli.py         the commands
tests/             tests that run without a database or AI model
```

Each agent keeps its instructions in `prompts/*.md`. `system.md` and `guardrails.md` together form
the main instructions. If `guardrails.md` is missing, the agent refuses to start. Review changes to
these files like code changes.

## Development

```bash
uv run pytest -o faulthandler_timeout=120   # 71 tests, including every UI page; no database or AI model needed
uv run ruff check src tests
uv run supply-chain-agent evals             # quality checks for all three agents
```

**CI** runs the linter, the tests, the quality checks, and a Docker build on every change. The quality
checks fail if a score drops more than 0.02 below `src/supply_chain_agent/evals/baseline.json`.
Only run `supply-chain-agent evals --update-baseline` when you changed behavior on purpose.

**The tests use a fake database**, and it has limits. It has no transactions and no partial indexes,
so tests turn transactions off. Search, change feeds, and transactions only work on a real Atlas
cluster, so test those there.

## Common problems

| Problem | What to do |
|---|---|
| `doctor` says search indexes are not ready | Search indexes take a few minutes to build. Run `validate --wait-indexes-seconds 600`. |
| `degraded` shows `retrieve_knowledge:variant=vector` | The cluster does not support some search steps. Check the MongoDB version and Atlas AI settings. |
| Creating an index fails with an embedding error | Atlas AI embeddings are off for the project, or the model in `ATLAS_EMBEDDING_MODEL` is not available. |
| The API says "LLM circuit open" | The AI model failed many times in a row. Fix the model endpoint. Then press reset on the Overview page, or call `POST /system/circuit/reset`. |
| Reorder alerts never get handled | Check that the `worker` is running. `serve` starts it for you. |
| The UI says "API unreachable" | Start the API, or set `API_URL`. If `API_KEY` is set, the UI needs the same value. |

## Where things came from

| Older project | What it gave this project |
|---|---|
| `supply-chain-agent` (tag `pre-consolidation`) | Packaging, the `validate` and `doctor` commands, customer and user scoping, Atlas search setup, and the Resolution agent's lookups |
| `Supply_Chain_Resolution_Agent` | Request routing, parallel lookups, failure handling, answer checks, the carrier routes, rules, and quality checks |
| `Supply_Chain_Reorder_Agent` | The worker, locks, model failure handling, order checks, auto-approval, safe order creation, the record of what each order used, the simulator, and Kafka |
| `Returns_Management_Agent` | The returns steps, fixed return answers, instruction files, rule rewards, supplier scores, the FastAPI service, and CI |

Full backups of the three older projects are saved as git bundles outside this project. To restore
one, run `git clone <name>.bundle`.
