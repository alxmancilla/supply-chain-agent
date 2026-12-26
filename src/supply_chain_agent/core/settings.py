from functools import lru_cache
from urllib.parse import urlparse

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def secret_configured(secret: SecretStr | None) -> bool:
    if secret is None:
        return False
    value = secret.get_secret_value().strip()
    return bool(value and not value.startswith("<"))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # MongoDB
    mongodb_uri: str = "mongodb+srv://<user>:<password>@<cluster>/?retryWrites=true&w=majority"
    mongodb_db: str = "supply_chain_agent"
    mongodb_server_selection_timeout_ms: int = 5000
    mongodb_transactions: bool = True
    checkpoint_ttl_seconds: int | None = 14 * 86400

    # Tenant / actor scoping
    realm_id: str = "demo_realm"
    user_id: str = "planner_001"

    # OpenAI-compatible LLM (primary)
    llm_api_key: SecretStr | None = None
    llm_base_url: str | None = None
    llm_model: str = "gpt-4.1-mini"
    llm_api_key_header: str | None = None
    llm_use_responses_api: bool | None = None
    llm_timeout_seconds: float = 60.0

    # Optional fallback LLM, used when the primary raises a retryable error.
    llm_fallback_api_key: SecretStr | None = None
    llm_fallback_base_url: str | None = None
    llm_fallback_model: str | None = None
    llm_fallback_api_key_header: str | None = None

    # Legacy Grove gateway variables (mapped onto the LLM_* settings when LLM_API_KEY is unset).
    grove_api_key: SecretStr | None = None
    grove_base_url: str | None = None
    grove_model: str | None = None

    llm_structured_max_attempts: int = 3
    llm_circuit_failure_threshold: int = 5
    llm_circuit_cooldown_seconds: int = 120

    # Atlas AI
    atlas_embedding_model: str = "voyage-4"
    atlas_rerank_model: str = "rerank-2.5-lite"
    atlas_native_rerank_enabled: bool = True
    atlas_hybrid_enabled: bool = True
    hybrid_vector_weight: float = 0.6
    hybrid_text_weight: float = 0.4

    # Memory / rules
    memory_dedup_score: float = 0.92
    rule_dedup_score: float = 0.92
    short_term_memory_ttl_seconds: int = 86400

    # Approval policies
    # Must stay below checkpoint_ttl_seconds: an approval cannot outlive the saved progress it resumes.
    approval_ttl_seconds: int = 7 * 86400
    resolution_auto_approve_max_usd: float = 0.0
    reorder_auto_approve_max_usd: float = 5000.0
    reorder_max_rejections: int = 3

    # Context engineering
    context_token_budget: int = 6000

    # API / UI
    api_url: str = "http://localhost:8000"
    api_key: SecretStr | None = None
    log_json: bool = False

    @property
    def llm_api_key_configured(self) -> bool:
        return self.effective_llm_api_key is not None

    @property
    def effective_llm_api_key(self) -> SecretStr | None:
        if secret_configured(self.llm_api_key):
            return self.llm_api_key
        if secret_configured(self.grove_api_key):
            return self.grove_api_key
        return None

    @property
    def _legacy_grove(self) -> bool:
        return not secret_configured(self.llm_api_key) and secret_configured(self.grove_api_key)

    @property
    def effective_llm_base_url(self) -> str | None:
        url = self.llm_base_url or (self.grove_base_url if self._legacy_grove else None)
        return url.rstrip("/") if url else None

    @property
    def effective_llm_model(self) -> str:
        if self._legacy_grove and self.grove_model:
            return self.grove_model
        return self.llm_model

    @property
    def effective_llm_api_key_header(self) -> str | None:
        if self.llm_api_key_header:
            return self.llm_api_key_header
        if self._legacy_grove or uses_header_auth(self.effective_llm_base_url):
            return "api-key"
        return None

    @property
    def effective_llm_use_responses_api(self) -> bool:
        if self.llm_use_responses_api is not None:
            return self.llm_use_responses_api
        return self._legacy_grove or uses_header_auth(self.effective_llm_base_url)

    @property
    def fallback_configured(self) -> bool:
        return secret_configured(self.llm_fallback_api_key) and bool(self.llm_fallback_model)

    @property
    def api_key_configured(self) -> bool:
        return secret_configured(self.api_key)

    @model_validator(mode="after")
    def _approvals_expire_before_checkpoints(self) -> "Settings":
        if self.checkpoint_ttl_seconds and self.approval_ttl_seconds >= self.checkpoint_ttl_seconds:
            raise ValueError("APPROVAL_TTL_SECONDS must be shorter than CHECKPOINT_TTL_SECONDS")
        return self


def uses_header_auth(base_url: str | None) -> bool:
    if not base_url:
        return False
    return "azure-api.net" in urlparse(base_url).netloc.lower()


@lru_cache
def get_settings() -> Settings:
    return Settings()
