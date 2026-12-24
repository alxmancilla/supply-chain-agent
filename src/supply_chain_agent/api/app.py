"""FastAPI service: the single entry point for the Streamlit UI, MCP clients and integrations."""

import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal
from uuid import uuid4

import structlog
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from supply_chain_agent import services
from supply_chain_agent.agents.base import TurnResult
from supply_chain_agent.agents.registry import resumer
from supply_chain_agent.core.approvals import ApprovalDecision
from supply_chain_agent.core.db import C
from supply_chain_agent.core.llm import CircuitOpenError
from supply_chain_agent.core.observability import configure_logging
from supply_chain_agent.core.runtime import Runtime, get_runtime
from supply_chain_agent.domain.model import AGENTS

log = structlog.get_logger()


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    thread_id: str | None = Field(default=None, max_length=120)


class ConsolidateRequest(BaseModel):
    agent_id: Literal["resolution", "reorder", "returns"]
    dry_run: bool = True
    threshold: float = Field(default=0.85, ge=0.5, le=1.0)


class ResumeRequest(ApprovalDecision):
    agent_id: Literal["resolution", "reorder", "returns"]


def rt() -> Runtime:
    return get_runtime()


def require_api_key(x_api_key: str | None = Header(default=None), runtime: Runtime = Depends(rt)) -> None:
    settings = runtime.settings
    if not settings.api_key_configured:
        return
    expected = settings.api_key.get_secret_value()  # type: ignore[union-attr]
    if not x_api_key or not secrets.compare_digest(x_api_key, expected):
        raise HTTPException(status_code=401, detail="invalid or missing X-API-Key")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    configure_logging(json=get_runtime().settings.log_json)
    yield


def create_app() -> FastAPI:
    app = FastAPI(
        lifespan=lifespan,
        title="Supply Chain Agent API",
        version="0.2.0",
        description="Healthcare distribution agents on LangGraph + MongoDB Atlas: shipment resolution, "
                    "replenishment and returns, with one approvals inbox.",
    )

    try:
        from prometheus_fastapi_instrumentator import Instrumentator

        Instrumentator().instrument(app).expose(app, endpoint="/metrics", include_in_schema=False)
    except ImportError:  # pragma: no cover
        pass

    @app.exception_handler(LookupError)
    def _not_found(_: Request, exc: LookupError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(services.ConflictError)
    def _conflict(_: Request, exc: services.ConflictError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(CircuitOpenError)
    def _circuit(_: Request, exc: CircuitOpenError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(Exception)
    def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled_error", path=request.url.path)
        return JSONResponse(status_code=500, content={"detail": f"internal error ({exc.__class__.__name__})"})

    @app.get("/health", tags=["system"])
    def health() -> dict[str, str]:
        return {"status": "ok"}

    secured = [Depends(require_api_key)]

    # ── system ────────────────────────────────────────────────────────────
    @app.get("/ready", tags=["system"], dependencies=secured)
    def ready(runtime: Runtime = Depends(rt)) -> dict[str, Any]:
        checks = services.readiness(runtime)
        return {"ok": all(c["ok"] for c in checks), "checks": checks}

    @app.get("/overview", tags=["system"], dependencies=secured)
    def overview(runtime: Runtime = Depends(rt)) -> dict[str, Any]:
        return services.overview(runtime)

    @app.post("/system/circuit/reset", tags=["system"], dependencies=secured)
    def reset_circuit(runtime: Runtime = Depends(rt)) -> dict[str, Any]:
        runtime.breaker.reset()
        return runtime.breaker.status()

    @app.post("/system/reset-demo", tags=["system"], dependencies=secured)
    def reset_demo(runtime: Runtime = Depends(rt)) -> dict[str, int]:
        return services.reset_demo(runtime)

    @app.get("/runs", tags=["system"], dependencies=secured)
    def runs(agent_id: str | None = None, limit: int = 50, runtime: Runtime = Depends(rt)) -> list[dict]:
        return services.list_docs(runtime, C.AGENT_RUNS, {"agent_id": agent_id} if agent_id else None,
                                  sort=[("created_at", -1)], limit=limit)

    # ── shared data ───────────────────────────────────────────────────────
    @app.get("/shipments", tags=["data"], dependencies=secured)
    def shipments(runtime: Runtime = Depends(rt)) -> list[dict]:
        return services.shipments(runtime)

    @app.get("/suppliers", tags=["data"], dependencies=secured)
    def suppliers(product_id: str | None = None, runtime: Runtime = Depends(rt)) -> list[dict]:
        return services.suppliers(runtime, product_id)

    @app.get("/carriers/options", tags=["data"], dependencies=secured)
    def carrier_options(lane_id: str, weight_lb: float | None = None, cold_chain: bool = False,
                        runtime: Runtime = Depends(rt)) -> dict[str, Any]:
        return services.carrier_options(runtime, lane_id.upper(), weight_lb, cold_chain)

    # ── approvals (one inbox for every agent) ─────────────────────────────
    @app.get("/approvals", tags=["approvals"], dependencies=secured)
    def approvals(status: str | None = "pending", agent_id: str | None = None,
                  runtime: Runtime = Depends(rt)) -> list[dict]:
        return runtime.approvals.list_approvals(status or None, agent_id)  # type: ignore[arg-type]

    @app.get("/approvals/{approval_id}", tags=["approvals"], dependencies=secured)
    def approval(approval_id: str, runtime: Runtime = Depends(rt)) -> dict[str, Any]:
        doc = runtime.approvals.get(approval_id)
        if doc is None:
            raise LookupError(f"approval {approval_id!r} not found")
        return doc

    @app.post("/approvals/{approval_id}/decision", tags=["approvals"], dependencies=secured)
    def decide(approval_id: str, decision: ApprovalDecision, runtime: Runtime = Depends(rt)) -> dict[str, Any]:
        return services.decide_approval(runtime, approval_id, decision)

    @app.post("/threads/{thread_id}/resume", tags=["approvals"], dependencies=secured)
    def resume(thread_id: str, body: ResumeRequest, runtime: Runtime = Depends(rt)) -> TurnResult:
        decision = ApprovalDecision(approved=body.approved, decided_by=body.decided_by, note=body.note)
        return resumer(body.agent_id)(runtime, thread_id, decision)

    # ── memory & procedures ───────────────────────────────────────────────
    @app.get("/procedures", tags=["memory"], dependencies=secured)
    def procedures(agent_id: str | None = None, status: str | None = None,
                   runtime: Runtime = Depends(rt)) -> list[dict]:
        return runtime.procedures.list_rules(agent_id, status or None)

    @app.get("/memories", tags=["memory"], dependencies=secured)
    def memories(agent_id: str | None = None, kind: str | None = None,
                 runtime: Runtime = Depends(rt)) -> list[dict]:
        return runtime.memory.list_memories(agent_id, kind)  # type: ignore[arg-type]

    @app.post("/memories/consolidate", tags=["memory"], dependencies=secured)
    def consolidate(body: ConsolidateRequest, runtime: Runtime = Depends(rt)) -> list[dict]:
        return runtime.memory.consolidate(body.agent_id, runtime.get_llm(), threshold=body.threshold,
                                          dry_run=body.dry_run)

    # ── resolution agent ──────────────────────────────────────────────────
    @app.post("/resolution/chat", tags=["resolution"], dependencies=secured)
    def resolution_chat(body: ChatRequest, runtime: Runtime = Depends(rt)) -> TurnResult:
        from supply_chain_agent.agents.resolution import service

        return service.chat(runtime, body.thread_id or f"res-{uuid4().hex[:10]}", body.message)

    # ── reorder agent ─────────────────────────────────────────────────────
    @app.get("/inventory", tags=["reorder"], dependencies=secured)
    def inventory(runtime: Runtime = Depends(rt)) -> list[dict]:
        from supply_chain_agent.agents.reorder import service

        return service.inventory_view(runtime)

    @app.get("/reorder/alerts", tags=["reorder"], dependencies=secured)
    def alerts(status: str | None = None, limit: int = 50, runtime: Runtime = Depends(rt)) -> list[dict]:
        from supply_chain_agent.agents.reorder import service

        return service.list_alerts(runtime, status or None, limit)

    @app.post("/reorder/alerts/{alert_id}/process", tags=["reorder"], dependencies=secured)
    def process_alert(alert_id: str, runtime: Runtime = Depends(rt)) -> TurnResult:
        from supply_chain_agent.agents.reorder import service

        return service.process_alert(runtime, alert_id, worker_id="api")

    @app.post("/reorder/drain", tags=["reorder"], dependencies=secured)
    def drain(limit: int = 5, runtime: Runtime = Depends(rt)) -> list[TurnResult]:
        from supply_chain_agent.agents.reorder import service

        return service.drain_pending(runtime, limit)

    @app.get("/purchase-orders", tags=["reorder"], dependencies=secured)
    def purchase_orders(status: str | None = None, limit: int = 50, runtime: Runtime = Depends(rt)) -> list[dict]:
        from supply_chain_agent.agents.reorder import service

        return service.list_purchase_orders(runtime, status or None, limit)

    @app.post("/reorder/extract-procedures", tags=["reorder"], dependencies=secured)
    def extract_procedures(runtime: Runtime = Depends(rt)) -> list[dict]:
        from supply_chain_agent.agents.reorder.extractor import extract_procedures as run

        return run(runtime)

    @app.post("/simulator/tick", tags=["reorder"], dependencies=secured)
    def simulator_tick(runtime: Runtime = Depends(rt)) -> dict[str, Any]:
        from supply_chain_agent.streaming.simulator import tick

        return tick(runtime)

    # ── returns agent ─────────────────────────────────────────────────────
    from supply_chain_agent.agents.returns.schemas import FeedbackRequest, ReturnRequest, RootCauseRequest

    class QuestionRequest(BaseModel):
        question: str = Field(min_length=1, max_length=500)

    @app.post("/returns", tags=["returns"], dependencies=secured)
    def submit_return(body: ReturnRequest, runtime: Runtime = Depends(rt)) -> TurnResult:
        from supply_chain_agent.agents.returns import service

        return service.submit_return(runtime, body)

    @app.get("/returns", tags=["returns"], dependencies=secured)
    def list_returns(status: str | None = None, category: str | None = None, limit: int = 50,
                     runtime: Runtime = Depends(rt)) -> list[dict]:
        from supply_chain_agent.agents.returns import service

        return service.list_returns(runtime, status or None, category or None, limit)

    @app.get("/returns/{return_id}", tags=["returns"], dependencies=secured)
    def get_return(return_id: str, runtime: Runtime = Depends(rt)) -> dict[str, Any]:
        from supply_chain_agent.agents.returns import service

        doc = service.get_return(runtime, return_id)
        if doc is None:
            raise LookupError(f"return {return_id!r} not found")
        return doc

    @app.post("/returns/{return_id}/feedback", tags=["returns"], dependencies=secured)
    def feedback(return_id: str, body: FeedbackRequest, runtime: Runtime = Depends(rt)) -> dict[str, Any]:
        from supply_chain_agent.agents.returns import service

        return service.record_feedback(runtime, return_id, body)

    @app.post("/returns/qa", tags=["returns"], dependencies=secured)
    def returns_qa(body: QuestionRequest, runtime: Runtime = Depends(rt)) -> dict[str, Any]:
        from supply_chain_agent.agents.returns import service

        return service.answer_question(runtime, body.question)

    @app.post("/returns/root-cause", tags=["returns"], dependencies=secured)
    def root_cause(body: RootCauseRequest, runtime: Runtime = Depends(rt)) -> dict[str, Any]:
        from supply_chain_agent.agents.returns import service

        return service.root_cause(runtime, body)

    @app.get("/agents", tags=["system"])
    def agents() -> list[str]:
        return list(AGENTS)

    return app


app = create_app()
