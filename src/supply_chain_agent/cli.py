import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table

app = typer.Typer(help="Healthcare distribution agents on LangGraph + MongoDB Atlas.", no_args_is_help=True)
console = Console()


def _print_checks(checks: list[dict[str, Any]]) -> None:
    table = Table("check", "ok", "detail")
    for c in checks:
        table.add_row(c["name"], "✅" if c["ok"] else "❌", c["detail"])
    console.print(table)


def _dump(obj: Any) -> None:
    console.print_json(json.dumps(obj, default=str))


@app.command()
def validate(
    reset: Annotated[bool, typer.Option(help="Delete this realm's operational data before seeding.")] = False,
    wait_indexes_seconds: int = 300,
    poll_seconds: int = 10,
) -> None:
    """Create collections and indexes, seed data, create search indexes and wait until they are queryable."""
    from supply_chain_agent.core.bootstrap import validate as run

    result = run(reset=reset, wait_indexes_seconds=wait_indexes_seconds, poll_seconds=poll_seconds)
    console.print(f"collections created: {result['collections'] or 'none'}")
    console.print(f"b-tree indexes ensured: {result['btree_indexes']}")
    console.print(f"seeded: {result['seeded']}")
    console.print(f"search indexes: {result['search_indexes']}")
    _print_checks(result["checks"])
    raise typer.Exit(0 if result["ok"] else 1)


@app.command()
def doctor() -> None:
    """Readiness checks (never prints secrets)."""
    from supply_chain_agent.core.bootstrap import doctor_ok, doctor_report

    checks = doctor_report()
    _print_checks(checks)
    raise typer.Exit(0 if doctor_ok(checks) else 1)


@app.command()
def api(host: str = "0.0.0.0", port: int = 8000, reload: bool = False, workers: int = 1) -> None:
    """Run the FastAPI service."""
    import uvicorn

    uvicorn.run("supply_chain_agent.api.app:app", host=host, port=port, reload=reload, workers=workers)


@app.command()
def ui(port: int = 8501, address: str = "0.0.0.0") -> None:
    """Run the Streamlit UI (talks to the API at API_URL)."""
    script = Path(__file__).parent / "ui" / "app.py"
    raise typer.Exit(subprocess.call([sys.executable, "-m", "streamlit", "run", str(script),
                                      "--server.port", str(port), "--server.address", address]))


@app.command()
def serve(api_port: int = 8000, ui_port: int = 8501, worker: bool = True, skip_validate: bool = False) -> None:
    """Validate Atlas, then run the API, the reorder worker and the UI together (local demo)."""
    if not skip_validate:
        from supply_chain_agent.core.bootstrap import validate as run

        result = run(wait_indexes_seconds=300)
        _print_checks(result["checks"])
        if not result["ok"]:
            raise typer.Exit(1)
    env = {**os.environ, "API_URL": f"http://localhost:{api_port}"}
    procs = [subprocess.Popen([sys.executable, "-m", "supply_chain_agent.cli", "api", "--port", str(api_port)],
                              env=env)]
    if worker:
        procs.append(subprocess.Popen([sys.executable, "-m", "supply_chain_agent.cli", "worker"], env=env))
    try:
        subprocess.call([sys.executable, "-m", "supply_chain_agent.cli", "ui", "--port", str(ui_port)], env=env)
    finally:
        for p in procs:
            p.terminate()


@app.command()
def ask(question: str, thread_id: str = "cli") -> None:
    """Ask the shipment resolution agent."""
    from supply_chain_agent.agents.resolution import service
    from supply_chain_agent.core.runtime import get_runtime

    turn = service.chat(get_runtime(), thread_id, question)
    console.print(turn.answer)
    if turn.approval:
        console.print(f"\n⏸  [bold]Pending approval[/bold] {turn.approval['approval_id']}: {turn.approval['title']}"
                      f" (${turn.approval.get('amount_usd') or 0:,.2f})")
        console.print(f"   supply-chain-agent decide {turn.approval['approval_id']} --approve|--reject")
    if turn.degraded:
        console.print(f"[yellow]degraded: {', '.join(turn.degraded)}[/yellow]")


@app.command()
def approvals(status: str = "pending", agent_id: str | None = None) -> None:
    """List approvals across all agents."""
    from supply_chain_agent.core.runtime import get_runtime

    table = Table("approval_id", "agent", "kind", "status", "amount", "title")
    for a in get_runtime().approvals.list_approvals(status or None, agent_id):  # type: ignore[arg-type]
        amount = f"${a['amount_usd']:,.2f}" if a.get("amount_usd") is not None else ""
        table.add_row(a["approval_id"], a["agent_id"], a["kind"], a["status"], amount, a["title"])
    console.print(table)


@app.command()
def decide(
    approval_id: str,
    approve: Annotated[bool, typer.Option("--approve/--reject")] = True,
    decided_by: str = "cli",
    note: str = "",
) -> None:
    """Approve or reject a pending approval; the waiting agent thread resumes."""
    from supply_chain_agent import services
    from supply_chain_agent.core.approvals import ApprovalDecision
    from supply_chain_agent.core.runtime import get_runtime

    result = services.decide_approval(get_runtime(), approval_id,
                                      ApprovalDecision(approved=approve, decided_by=decided_by, note=note))
    _dump({"approval": result["approval"], "answer": (result.get("turn") or {}).get("answer")})


@app.command()
def worker() -> None:
    """Run the reorder worker (change stream on reorder alerts)."""
    from supply_chain_agent.agents.reorder.worker import run_worker
    from supply_chain_agent.core.observability import configure_logging
    from supply_chain_agent.core.runtime import get_runtime

    runtime = get_runtime()
    configure_logging(json=runtime.settings.log_json)
    stop = threading.Event()
    try:
        run_worker(runtime, stop)
    except KeyboardInterrupt:
        stop.set()


@app.command()
def simulate(interval_seconds: float = 10.0) -> None:
    """Run the inventory consumption / delivery simulator."""
    from supply_chain_agent.core.observability import configure_logging
    from supply_chain_agent.core.runtime import get_runtime
    from supply_chain_agent.streaming.simulator import run

    runtime = get_runtime()
    configure_logging(json=runtime.settings.log_json)
    stop = threading.Event()
    try:
        run(runtime, stop, interval_seconds=interval_seconds)
    except KeyboardInterrupt:
        stop.set()


@app.command("kafka-consume")
def kafka_consume(bootstrap: str = "localhost:9092", topic: str = "wms-inventory-events") -> None:
    """Consume WMS inventory events from Kafka (requires the `kafka` extra)."""
    from supply_chain_agent.core.runtime import get_runtime
    from supply_chain_agent.streaming.kafka_bridge import consume

    stop = threading.Event()
    try:
        consume(get_runtime(), stop, bootstrap=bootstrap, topic=topic)
    except KeyboardInterrupt:
        stop.set()


@app.command("extract-procedures")
def extract_procedures() -> None:
    """Propose supplier rules from repeated approved orders (proposals need approval)."""
    from supply_chain_agent.agents.reorder.extractor import extract_procedures as run
    from supply_chain_agent.core.runtime import get_runtime

    _dump(run(get_runtime()))


@app.command("consolidate-memories")
def consolidate_memories(agent_id: str = "resolution", threshold: float = 0.85, apply: bool = False) -> None:
    """Merge near-duplicate semantic memories into canonical facts (dry run unless --apply)."""
    from supply_chain_agent.core.runtime import get_runtime

    rt = get_runtime()
    _dump(rt.memory.consolidate(agent_id, rt.get_llm(), threshold=threshold, dry_run=not apply))


@app.command()
def mcp(transport: str = "stdio") -> None:
    """Run the MCP server (stdio or streamable-http)."""
    from supply_chain_agent.mcp_server import main as run

    run(transport)


@app.command()
def evals(update_baseline: bool = False) -> None:
    """Run offline evals and compare with the committed baseline."""
    from supply_chain_agent.evals.runner import main as run

    raise typer.Exit(run(update_baseline=update_baseline))


def main() -> None:
    app()


if __name__ == "__main__":
    main()
