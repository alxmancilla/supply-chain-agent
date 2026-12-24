"""Process-wide wiring: one Mongo client, one checkpointer, shared stores and a lazily built LLM."""

import threading
from dataclasses import dataclass, field
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from pymongo.database import Database

from supply_chain_agent.core.approvals import ApprovalStore
from supply_chain_agent.core.db import get_client, get_database
from supply_chain_agent.core.llm import LLM, CircuitBreaker, build_chat_model
from supply_chain_agent.core.locks import ResourceLock
from supply_chain_agent.core.memory import MemoryStore
from supply_chain_agent.core.procedures import ProcedureStore
from supply_chain_agent.core.settings import Settings, get_settings


@dataclass
class Runtime:
    settings: Settings
    client: Any
    db: Database
    checkpointer: BaseCheckpointSaver
    llm_factory: Any = None
    searcher: Any = None
    _llm: LLM | None = field(default=None, init=False, repr=False)
    _graphs: dict[str, Any] = field(default_factory=dict, init=False, repr=False)
    _llm_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _graph_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def __post_init__(self) -> None:
        kwargs = {"searcher": self.searcher} if self.searcher else {}
        self.approvals = ApprovalStore(self.db, self.settings)
        self.memory = MemoryStore(self.db, self.settings, **kwargs)
        self.procedures = ProcedureStore(self.db, self.settings, self.approvals, **kwargs)
        self.locks = ResourceLock(self.db, self.settings.realm_id)
        self.breaker = CircuitBreaker(
            self.db,
            self.settings.realm_id,
            self.settings.llm_circuit_failure_threshold,
            self.settings.llm_circuit_cooldown_seconds,
        )

    @property
    def realm_id(self) -> str:
        return self.settings.realm_id

    def get_llm(self) -> LLM:
        """Built on first use. A method, not a property: LangGraph inspects node closures at compile
        time and would otherwise trigger the build (and its API-key check) while compiling."""
        with self._llm_lock:
            if self._llm is None:
                model = self.llm_factory() if self.llm_factory else build_chat_model(self.settings)
                self._llm = LLM(model, self.breaker, self.settings.llm_structured_max_attempts)
            return self._llm

    def set_llm(self, llm: LLM | None) -> None:
        with self._llm_lock:
            self._llm = llm

    def graph(self, name: str, builder: Any) -> Any:
        """Compile each agent graph once per runtime."""
        with self._graph_lock:
            if name not in self._graphs:
                self._graphs[name] = builder(self)
            return self._graphs[name]

    def search(self, *args: Any, **kwargs: Any) -> Any:
        from supply_chain_agent.core import retrieval

        return (self.searcher or retrieval.search)(*args, **kwargs)

    def close(self) -> None:
        close = getattr(self.client, "close", None)
        if close:
            close()


_runtime: Runtime | None = None
_runtime_lock = threading.Lock()


def build_runtime(settings: Settings | None = None) -> Runtime:
    from langgraph.checkpoint.mongodb import MongoDBSaver

    settings = settings or get_settings()
    client = get_client(settings)
    saver = MongoDBSaver(client, db_name=settings.mongodb_db, ttl=settings.checkpoint_ttl_seconds)
    return Runtime(settings=settings, client=client, db=get_database(client, settings), checkpointer=saver)


def get_runtime() -> Runtime:
    global _runtime
    with _runtime_lock:
        if _runtime is None:
            _runtime = build_runtime()
        return _runtime


def set_runtime(runtime: Runtime | None) -> None:
    global _runtime
    with _runtime_lock:
        _runtime = runtime
