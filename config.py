# Enterprise Configuration Management (PostgreSQL-Only + Air-Gapped Local LLM Gateway)

from enum import Enum
from typing import Literal, Optional, Union

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Environment(str, Enum):
    DEVELOPMENT = "development"
    STAGING = "staging"
    PRODUCTION = "production"
    TESTING = "testing"


# Width of the pgvector `embedding_vec` columns created by migration 20261228_03.
# Keep in sync with that migration; see the EMBEDDING_DIM note inside Settings.
PGVECTOR_SCHEMA_DIM = 384


class Settings(BaseSettings):
    """Application settings with strict PostgreSQL & air-gapped local LLM defaults."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # ==========================================
    # ENVIRONMENT & APP SETTINGS
    # ==========================================
    ENVIRONMENT: Environment = Field(default=Environment.DEVELOPMENT)
    APP_NAME: str = Field(default="Elevare")
    APP_VERSION: str = Field(default="2.0.0")
    DEBUG: bool = Field(default=False)

    # ==========================================
    # SERVER CONFIGURATION
    # ==========================================
    HOST: str = Field(default="0.0.0.0")
    PORT: int = Field(default=8000)
    RELOAD: bool = Field(default=False)
    WORKERS: int = Field(default=1)

    # ==========================================
    # DATABASE CONFIGURATION (PostgreSQL Only)
    # ==========================================
    DATABASE_URL: str = Field(
        default="postgresql+asyncpg://elevare:elevare_secret@localhost:5432/elevare_db"
    )
    TEST_DATABASE_URL: Optional[str] = Field(default=None)
    DATABASE_POOL_SIZE: int = Field(default=10)
    DATABASE_MAX_OVERFLOW: int = Field(default=20)
    DATABASE_POOL_TIMEOUT: int = Field(default=30)
    DATABASE_POOL_RECYCLE: int = Field(default=3600)

    # ==========================================
    # REDIS CONFIGURATION & DURABLE EXECUTION STREAMS
    # ==========================================
    REDIS_URL: str = Field(default="redis://localhost:6379/0")
    REDIS_PASSWORD: Optional[str] = Field(default=None)
    REDIS_MAX_CONNECTIONS: int = Field(default=10)
    REDIS_SOCKET_TIMEOUT: int = Field(default=5)
    REDIS_SOCKET_CONNECT_TIMEOUT: int = Field(default=5)

    AGENT_STREAM_KEY: str = Field(default="elevare:agent_jobs")
    AGENT_CONSUMER_GROUP: str = Field(default="elevare_workers")
    AGENT_DLQ_STREAM_KEY: str = Field(default="elevare:agent_jobs:dlq")
    AGENT_JOB_MAX_RETRIES: int = Field(default=3, ge=1, le=20)
    AGENT_CLAIM_IDLE_MS: int = Field(default=60_000, ge=1_000, le=3_600_000)
    IDEMPOTENCY_TTL_SECONDS: int = Field(default=86_400, ge=60, le=2_592_000)
    IDEMPOTENCY_LEASE_SECONDS: int = Field(default=120, ge=1, le=3_600)

    # ==========================================
    # SECURITY & AUTHENTICATION
    # ==========================================
    SECRET_KEY: str = Field(default="CHANGE_THIS_IN_PRODUCTION_USE_SECURE_RANDOM_KEY")
    JWT_SECRET_KEY: str = Field(default="CHANGE_THIS_IN_PRODUCTION_USE_SECURE_RANDOM_KEY")
    JWT_ALGORITHM: str = Field(default="HS256")
    JWT_ISSUER: str = Field(default="elevare")
    JWT_AUDIENCE: str = Field(default="elevare-api")
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=30)
    REFRESH_TOKEN_EXPIRE_DAYS: int = Field(default=7)
    BCRYPT_ROUNDS: int = Field(default=12)

    # CORS settings
    CORS_ORIGINS: Union[str, list[str]] = Field(
        default=["http://localhost:3000", "http://localhost:8000"]
    )
    CORS_CREDENTIALS: bool = Field(default=True)
    CORS_METHODS: list[str] = Field(default=["*"])
    CORS_HEADERS: list[str] = Field(default=["*"])

    # ==========================================
    # MODEL GATEWAY (ZERO-KEY AIR-GAPPED LOCAL / TAILSCALE MLX + MOCK MODE)
    # ==========================================
    LLM_PROVIDER: Literal["mock", "openai_compatible"] = Field(default="mock")
    LLM_BASE_URL: str = Field(default="http://127.0.0.1:8080/v1")
    TIER2_BASE_URL: Optional[str] = Field(default=None)
    LLM_API_KEY: str = Field(default="")
    ALLOW_REMOTE_PUBLIC_LLM: bool = Field(default=False)
    SEND_RESPONSE_FORMAT: bool = Field(default=True)

    # Model Registry (swappable to fine-tuned QLoRA/GRPO SLM adapter)
    TIER1_MODEL: str = Field(default="mlx-community/Qwen3-4B-Instruct")
    TIER2_MODEL: str = Field(default="mlx-community/Qwen3-8B")
    CUSTOM_SLM_ADAPTER: Optional[str] = Field(default=None)

    # Task-aware routing (compound AI): Tier-1 calls made with task_type="chat" go to this model/endpoint.
    # structured / tool_routing / rag stay on Tier 1 (the fine-tuned elevare-slm-4b). Both default to Tier 1,
    # so routing is a no-op until set, e.g. LLM_CHAT_MODEL=mlx-community/Qwen3-4B-Instruct-2507-4bit.
    LLM_CHAT_MODEL: Optional[str] = Field(default=None)
    LLM_CHAT_BASE_URL: Optional[str] = Field(default=None)

    # Per-tier decoding & timeout controls (never rely on mlx_lm.server 512 default)
    TIER1_TEMPERATURE: float = Field(default=0.0, ge=0.0, le=2.0)
    TIER2_TEMPERATURE: float = Field(default=0.2, ge=0.0, le=2.0)
    TIER1_MAX_TOKENS: int = Field(default=1536, ge=64, le=16384)
    TIER2_MAX_TOKENS: int = Field(default=3072, ge=64, le=32768)
    TIER1_ENABLE_THINKING: bool = Field(default=False)
    TIER2_ENABLE_THINKING: bool = Field(default=True)
    TIER1_TIMEOUT_SECONDS: float = Field(default=30.0, gt=0.0, le=300.0)
    TIER2_TIMEOUT_SECONDS: float = Field(default=60.0, gt=0.0, le=600.0)

    # Hard FinOps & Loop Circuit Breakers
    RUN_MAX_STEPS: int = Field(default=12, ge=1, le=100)
    RUN_MAX_TOKENS: int = Field(default=24000, ge=256, le=500000)
    RUN_MAX_WALL_TIME_SECONDS: float = Field(default=90.0, gt=0.0, le=600.0)
    LLM_CIRCUIT_BREAKER_THRESHOLD: int = Field(default=5, ge=1, le=50)
    LLM_CIRCUIT_BREAKER_COOLDOWN_SECONDS: float = Field(default=30.0, gt=0.0, le=600.0)

    # Optional PII-scrubbed Qwen3 chat JSONL trajectory capture for mlx_lm.lora fine-tuning
    TRAJECTORY_CAPTURE_PATH: Optional[str] = Field(default=None)

    # Stage 1 Matching & Hybrid RAG Embedding / Reranking / Context Budgets
    # ("lexical" and "hashed" run 100% air-gapped with 0-GB model footprint)
    EMBEDDING_MODE: Literal["lexical", "hashed", "openai_compatible", "sentence_transformers"] = Field(
        default="lexical"
    )
    # EMBEDDING_DIM <-> SCHEMA COUPLING
    # Migration 20261228_03 creates pgvector columns as `vector(384)` (== PGVECTOR_SCHEMA_DIM)
    # whenever the `vector` extension is available (Docker/CI `pgvector/pgvector` image).
    # Changing EMBEDDING_DIM on such a database REQUIRES a new Alembic migration that alters
    # `knowledge_chunks.embedding_vec` / `episodic_memories.embedding_vec` to `vector(<new dim>)`,
    # rebuilds the HNSW indexes, and re-embeds existing rows. `HybridRetriever` checks this at
    # first use and raises `EmbeddingDimensionMismatchError` instead of silently failing casts.
    # Databases WITHOUT pgvector use `DOUBLE PRECISION[]` only and accept any dimension, but
    # mixing dimensions across re-ingests still breaks cosine scoring: re-embed after a change.
    EMBEDDING_DIM: int = Field(
        default=384,
        ge=32,
        le=4096,
        description=(
            "Dense embedding width. Must equal the pgvector column width (PGVECTOR_SCHEMA_DIM=384) "
            "when pgvector is enabled; changing it requires a schema migration + re-embedding."
        ),
    )
    EMBEDDING_MODEL: str = Field(default="text-embedding-local")
    RERANKER_MODE: Literal["lexical_proximity", "cross_encoder"] = Field(
        default="lexical_proximity"
    )
    HYBRID_RRF_K: int = Field(default=60, ge=1, le=1000)
    ARTIFACT_EXTERNALIZE_THRESHOLD_BYTES: int = Field(default=2048, ge=128, le=1_048_576)
    CONTEXT_MAX_TOKENS: int = Field(default=6000, ge=256, le=200_000)

    # ==========================================
    # OPTIONAL EXTERNAL INTEGRATIONS
    # ==========================================
    GITHUB_API_TOKEN: Optional[str] = Field(default=None)
    GITHUB_API_URL: str = Field(default="https://api.github.com")
    GITHUB_RATE_LIMIT_PER_HOUR: int = Field(default=5000)
    SERP_API_KEY: Optional[str] = Field(default=None)
    ANGELLIST_API_KEY: Optional[str] = Field(default=None)

    # Email service (SMTP / SendGrid)
    EMAIL_ENABLED: bool = Field(default=False)
    EMAIL_FROM: str = Field(default="noreply@elevare.com")
    SMTP_HOST: Optional[str] = Field(default=None)
    SMTP_PORT: int = Field(default=587)
    SMTP_USER: Optional[str] = Field(default=None)
    SMTP_PASSWORD: Optional[str] = Field(default=None)
    SENDGRID_API_KEY: Optional[str] = Field(default=None)

    # ==========================================
    # RATE LIMITING & CACHING
    # ==========================================
    RATE_LIMIT_ENABLED: bool = Field(default=True)
    RATE_LIMIT_PER_MINUTE: int = Field(default=60)
    RATE_LIMIT_PER_HOUR: int = Field(default=1000)
    CACHE_ENABLED: bool = Field(default=True)
    CACHE_TTL_SECONDS: int = Field(default=300)
    CACHE_MAX_SIZE: int = Field(default=1000)

    # ==========================================
    # LOGGING & OBSERVABILITY (OpenTelemetry + Arize Phoenix + Prometheus)
    # ==========================================
    LOG_LEVEL: str = Field(default="INFO")
    LOG_FORMAT: str = Field(default="json")
    LOG_FILE: Optional[str] = Field(default=None)
    LOG_ROTATION: str = Field(default="100 MB")
    LOG_RETENTION: str = Field(default="30 days")

    OTEL_SERVICE_NAME: str = Field(default="elevare-backend")
    OTEL_EXPORTER_OTLP_ENDPOINT: Optional[str] = Field(default=None)

    SENTRY_DSN: Optional[str] = Field(default=None)
    SENTRY_ENVIRONMENT: Optional[str] = Field(default=None)
    SENTRY_TRACES_SAMPLE_RATE: float = Field(default=0.1)

    METRICS_ENABLED: bool = Field(default=True)
    METRICS_REQUIRE_AUTH: bool = Field(default=True)
    METRICS_PORT: int = Field(default=9090)

    # ==========================================
    # FILE STORAGE
    # ==========================================
    UPLOAD_MAX_SIZE_MB: int = Field(default=10)

    # ==========================================
    # SPRINT 5: ISOLATED CODE-EXECUTION SANDBOX
    # ==========================================
    # auto -> "docker" in production, "local" otherwise. "local" is a dev/test-only
    # subprocess backend (defense in depth, NOT an isolation boundary) and is refused at
    # startup when ENVIRONMENT=production. See docs/SECURITY_POLICY.md.
    SANDBOX_BACKEND: Literal["auto", "docker", "local", "remote", "disabled"] = Field(default="auto")
    # remote = the worker-side client for the separate Sandbox Runner service (services/sandbox/remote_backend.py).
    # The URL must be internal (loopback / RFC1918 / Tailscale / single-label host); the token is a bearer secret.
    SANDBOX_REMOTE_URL: Optional[str] = Field(default=None)
    SANDBOX_REMOTE_TOKEN: str = Field(default="")
    SANDBOX_IMAGE: str = Field(default="elevare-sandbox:latest")
    SANDBOX_DOCKER_RUNTIME: Optional[str] = Field(
        default=None, description="OCI runtime for sandbox containers, e.g. 'runsc' (gVisor) in production."
    )
    SANDBOX_TIMEOUT_SECONDS: float = Field(default=10.0, gt=0.0, le=120.0)
    SANDBOX_MEMORY_MB: int = Field(default=256, ge=64, le=4096)
    SANDBOX_CPUS: float = Field(default=0.5, gt=0.0, le=4.0)
    SANDBOX_PIDS_LIMIT: int = Field(default=64, ge=8, le=1024)
    SANDBOX_MAX_OUTPUT_BYTES: int = Field(default=2_000_000, ge=1024, le=32_000_000)

    # ==========================================
    # SPRINT 5: POLICY-AS-CODE
    # ==========================================
    TOOL_POLICY_PATH: str = Field(default="policies/tool_policy.json")

    # ==========================================
    # HITL + REMOTE STATELESS STREAMABLE HTTP MCP SERVER (Sprint 6)
    # ==========================================
    # When True, the user who requested a Tier-2 call may not approve it (403).
    HITL_REQUIRE_DISTINCT_APPROVER: bool = Field(default=False)
    MCP_ENABLED: bool = Field(default=True)
    # Browser Origins allowed to call POST /mcp (DNS-rebinding defense). Empty = CORS_ORIGINS.
    # Requests WITHOUT an Origin header (non-browser MCP clients) are allowed.
    MCP_ALLOWED_ORIGINS: Union[str, list[str]] = Field(default_factory=list)
    MCP_MAX_BODY_BYTES: int = Field(default=1_048_576, ge=1024, le=16_777_216)
    # Spec default (False): a missing MCP-Protocol-Version header means 2025-03-26.
    # True: the header is mandatory on every post-initialize request. Unsupported values are
    # always rejected with 400 in both modes.
    MCP_STRICT_PROTOCOL_HEADER: bool = Field(default=False)
    UPLOAD_ALLOWED_EXTENSIONS: list[str] = Field(
        default=[".jpg", ".jpeg", ".png", ".pdf", ".doc", ".docx"]
    )
    STORAGE_TYPE: str = Field(default="local")
    S3_BUCKET: Optional[str] = Field(default=None)
    S3_REGION: Optional[str] = Field(default="us-east-1")
    AWS_ACCESS_KEY_ID: Optional[str] = Field(default=None)
    AWS_SECRET_ACCESS_KEY: Optional[str] = Field(default=None)

    # ==========================================
    # FEATURE FLAGS & BUSINESS LOGIC
    # ==========================================
    FEATURE_COFOUNDER_MATCHING: bool = Field(default=True)
    FEATURE_AI_MENTOR: bool = Field(default=True)
    FEATURE_COLLABORATION: bool = Field(default=True)
    FEATURE_DIMENSIONAL_ANALYSIS: bool = Field(default=True)
    FEATURE_REAL_GITHUB_API: bool = Field(default=False)
    FEATURE_EMAIL_NOTIFICATIONS: bool = Field(default=False)

    MIN_IDEA_LENGTH: int = Field(default=20)
    MAX_IDEA_LENGTH: int = Field(default=5000)
    COFOUNDER_MATCH_TOP_K: int = Field(default=10)
    COFOUNDER_MIN_MATCH_SCORE: float = Field(default=0.4)
    DEFAULT_PAGE_SIZE: int = Field(default=20)
    MAX_PAGE_SIZE: int = Field(default=100)

    # ==========================================
    # VALIDATORS
    # ==========================================
    @field_validator("ENVIRONMENT", mode="before")
    @classmethod
    def validate_environment(cls, v):
        if isinstance(v, str):
            return Environment(v.lower())
        return v

    @field_validator("CORS_ORIGINS", "MCP_ALLOWED_ORIGINS", mode="before")
    @classmethod
    def validate_cors_origins(cls, v):
        if isinstance(v, str):
            return [origin.strip() for origin in v.split(",")]
        return v

    @field_validator("DATABASE_URL")
    @classmethod
    def validate_postgres_database_url(cls, v: str) -> str:
        lowered = (v or "").strip().lower()
        if "sqlite" in lowered:
            raise ValueError("SQLite is not supported. Configure a PostgreSQL DATABASE_URL.")
        if not (lowered.startswith("postgresql://") or lowered.startswith("postgresql+")):
            raise ValueError(
                "DATABASE_URL must be a PostgreSQL connection string "
                "(e.g., postgresql+asyncpg://user:pass@host:5432/dbname)."
            )
        return v

    @model_validator(mode="after")
    def validate_production_settings(self):
        if self.ENVIRONMENT == Environment.PRODUCTION:
            if "CHANGE_THIS" in self.SECRET_KEY or len(self.SECRET_KEY) < 32:
                raise ValueError("SECRET_KEY must be a secure random key (>=32 chars) in production")
            if "CHANGE_THIS" in self.JWT_SECRET_KEY or len(self.JWT_SECRET_KEY) < 32:
                raise ValueError("JWT_SECRET_KEY must be a secure random key (>=32 chars) in production")
            if self.SANDBOX_BACKEND == "local":
                raise ValueError(
                    "SANDBOX_BACKEND=local is a dev/test-only subprocess backend and is refused in "
                    "production; use 'docker' (gVisor runsc runtime recommended) or 'disabled'."
                )
            if "*" in self.mcp_allowed_origins:
                raise ValueError("MCP_ALLOWED_ORIGINS (or CORS_ORIGINS fallback) must not contain '*' in production")
        return self

    # ==========================================
    # COMPUTED PROPERTIES
    # ==========================================
    @property
    def mcp_allowed_origins(self) -> list[str]:
        origins = self.MCP_ALLOWED_ORIGINS or self.CORS_ORIGINS or []
        if isinstance(origins, str):
            origins = [origins]
        return [o.strip().rstrip("/").lower() for o in origins if o and o.strip()]

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT == Environment.PRODUCTION

    @property
    def is_development(self) -> bool:
        return self.ENVIRONMENT == Environment.DEVELOPMENT

    @property
    def is_testing(self) -> bool:
        return self.ENVIRONMENT == Environment.TESTING

    @property
    def effective_tier1_model(self) -> str:
        return self.CUSTOM_SLM_ADAPTER or self.TIER1_MODEL

    @property
    def effective_tier2_base_url(self) -> str:
        return self.TIER2_BASE_URL or self.LLM_BASE_URL

    @property
    def effective_chat_model(self) -> str:
        return self.LLM_CHAT_MODEL or self.effective_tier1_model

    @property
    def effective_chat_base_url(self) -> str:
        return self.LLM_CHAT_BASE_URL or self.LLM_BASE_URL


settings = Settings()


def get_settings() -> Settings:
    return settings


__all__ = ["settings", "get_settings", "Environment", "Settings"]
