import mongomock
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from supply_chain_agent.core.runtime import Runtime, set_runtime
from supply_chain_agent.core.settings import Settings
from supply_chain_agent.domain.seed import seed
from tests.fakes import ScriptedChat, lexical_search


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        mongodb_uri="mongodb://fake",
        mongodb_transactions=False,
        llm_api_key="test-key",
        api_key=None,
    )


@pytest.fixture
def chat() -> ScriptedChat:
    return ScriptedChat(lambda system, user: "OK")


@pytest.fixture
def runtime(settings: Settings, chat: ScriptedChat) -> Runtime:
    client = mongomock.MongoClient(tz_aware=True)
    db = client[settings.mongodb_db]
    seed(db, settings)
    rt = Runtime(settings=settings, client=client, db=db, checkpointer=InMemorySaver(),
                 llm_factory=lambda: chat, searcher=lexical_search)
    set_runtime(rt)
    yield rt
    set_runtime(None)
