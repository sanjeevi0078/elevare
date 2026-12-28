"""
Vendor-Agnostic OpenTelemetry + OpenInference OTLP Observability
=================================================================

Instruments ModelGateway, tool invocations, and workflow nodes with standard
OpenTelemetry spans and OpenInference semantic attributes (`openinference.span.kind`,
`llm.model_name`, `llm.token_count.*`) exported to self-hosted Arize Phoenix via
OTLP/HTTP (`OTEL_EXPORTER_OTLP_ENDPOINT`).

Gracefully degrades to a silent no-op tracer when Phoenix is offline or during pytest,
and supports `install_in_memory_exporter()` for deterministic span assertions in tests.
"""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from typing import Any, Dict, Generator, Optional

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

from config import settings

logger = logging.getLogger(__name__)

# =============================================================================
# PROMETHEUS METRICS
# =============================================================================

LLM_REQUESTS_TOTAL = Counter(
    "elevare_llm_requests_total",
    "Total LLM gateway invocations by tier, model, and status",
    ["tier", "model_id", "status"],
)
LLM_TOKENS_TOTAL = Counter(
    "elevare_llm_tokens_total",
    "Total LLM tokens consumed by tier, model, and direction",
    ["tier", "model_id", "direction"],
)
LLM_LATENCY_SECONDS = Histogram(
    "elevare_llm_latency_seconds",
    "LLM gateway latency in seconds",
    ["tier", "model_id"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0),
)
LLM_FALLBACKS_TOTAL = Counter(
    "elevare_llm_fallbacks_total",
    "Total Tier-1 to Tier-2 escalations triggered by schema failure or timeout",
    ["reason"],
)
CIRCUIT_BREAKER_TRIPS_TOTAL = Counter(
    "elevare_circuit_breaker_trips_total",
    "Total FinOps budget or backend circuit breaker trips",
    ["kind"],
)


def record_llm_metrics(
    *,
    tier: str,
    model_id: str,
    status: str,
    prompt_tokens: int,
    completion_tokens: int,
    latency_ms: float,
    fallback_triggered: bool = False,
    fallback_reason: str = "",
    circuit_breaker_tripped: bool = False,
    breaker_kind: str = "",
) -> None:
    LLM_REQUESTS_TOTAL.labels(tier=tier, model_id=model_id, status=status).inc()
    if prompt_tokens > 0:
        LLM_TOKENS_TOTAL.labels(tier=tier, model_id=model_id, direction="prompt").inc(prompt_tokens)
    if completion_tokens > 0:
        LLM_TOKENS_TOTAL.labels(tier=tier, model_id=model_id, direction="completion").inc(
            completion_tokens
        )
    LLM_LATENCY_SECONDS.labels(tier=tier, model_id=model_id).observe(max(0.0, latency_ms / 1000.0))
    if fallback_triggered:
        LLM_FALLBACKS_TOTAL.labels(reason=fallback_reason or "tier1_failure").inc()
    if circuit_breaker_tripped:
        CIRCUIT_BREAKER_TRIPS_TOTAL.labels(kind=breaker_kind or "budget").inc()


def render_prometheus_metrics() -> tuple[bytes, str]:
    return generate_latest(), CONTENT_TYPE_LATEST


# =============================================================================
# OPENTELEMETRY TRACER MANAGEMENT (VENDOR-AGNOSTIC OTLP)
# =============================================================================


class TelemetryManager:
    """Manages an OpenTelemetry TracerProvider with safe OTLP export and test hooks."""

    def __init__(self) -> None:
        self._provider: Optional[TracerProvider] = None
        self._initialized: bool = False
        self._in_memory_exporter: Optional[InMemorySpanExporter] = None

    def init(
        self,
        *,
        service_name: Optional[str] = None,
        otlp_endpoint: Optional[str] = None,
    ) -> TracerProvider:
        if self._initialized and self._provider is not None:
            return self._provider

        svc = service_name or settings.OTEL_SERVICE_NAME
        endpoint = otlp_endpoint if otlp_endpoint is not None else settings.OTEL_EXPORTER_OTLP_ENDPOINT

        resource = Resource.create(
            {
                "service.name": svc,
                "service.version": settings.APP_VERSION,
                "deployment.environment": settings.ENVIRONMENT.value,
            }
        )
        provider = TracerProvider(resource=resource)

        # Attach OTLP HTTP exporter ONLY when explicitly configured and not in testing mode
        if endpoint and not settings.is_testing:
            try:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                    OTLPSpanExporter,
                )

                exporter = OTLPSpanExporter(endpoint=endpoint, timeout=5)
                provider.add_span_processor(BatchSpanProcessor(exporter))
                logger.info(f"📡 OpenTelemetry OTLP exporter configured -> {endpoint}")
            except Exception as exc:
                logger.warning(f"⚠️ OTLP exporter unavailable ({exc}); falling back to no-op spans")
        else:
            logger.debug("OpenTelemetry running in local no-op mode (OTEL_EXPORTER_OTLP_ENDPOINT unset or testing)")

        self._provider = provider
        self._initialized = True
        try:
            trace.set_tracer_provider(provider)
        except Exception:
            # OTel global provider can only be set once per process; keep local provider authoritative
            pass
        return provider

    def install_in_memory_exporter(self) -> InMemorySpanExporter:
        """Attach a fresh InMemorySpanExporter for deterministic unit-test assertions."""
        if self._provider is None:
            self.init(otlp_endpoint="")
        assert self._provider is not None
        exporter = InMemorySpanExporter()
        self._in_memory_exporter = exporter
        self._provider.add_span_processor(SimpleSpanProcessor(exporter))
        return exporter

    @property
    def tracer(self):
        if self._provider is None:
            self.init()
        assert self._provider is not None
        return self._provider.get_tracer("elevare.telemetry", settings.APP_VERSION)

    def shutdown(self) -> None:
        if self._provider is not None:
            try:
                self._provider.shutdown()
            except Exception:
                pass


_telemetry_manager = TelemetryManager()


def init_telemetry(
    *, service_name: Optional[str] = None, otlp_endpoint: Optional[str] = None
) -> TracerProvider:
    return _telemetry_manager.init(service_name=service_name, otlp_endpoint=otlp_endpoint)


def get_telemetry() -> TelemetryManager:
    return _telemetry_manager


def install_in_memory_exporter() -> InMemorySpanExporter:
    return _telemetry_manager.install_in_memory_exporter()


def _set_safe_attributes(span, attributes: Dict[str, Any]) -> None:
    for key, value in attributes.items():
        if value is None:
            continue
        if isinstance(value, (bool, int, float, str)):
            span.set_attribute(key, value)
        else:
            span.set_attribute(key, str(value))


@contextmanager
def llm_span(
    name: str,
    *,
    tenant_id: str = "default",
    tier: str = "tier1",
    model_id: str = "",
    extra: Optional[Dict[str, Any]] = None,
) -> Generator[Dict[str, Any], None, None]:
    """Context manager emitting an OpenInference `LLM` span with full FinOps attributes."""
    started = time.perf_counter()
    state: Dict[str, Any] = {
        "tenant_id": tenant_id,
        "tier": tier,
        "model_id": model_id,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "fallback_triggered": False,
        "circuit_breaker_tripped": False,
        **(extra or {}),
    }
    with _telemetry_manager.tracer.start_as_current_span(name) as span:
        try:
            yield state
        finally:
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            prompt_toks = int(state.get("prompt_tokens", 0))
            comp_toks = int(state.get("completion_tokens", 0))
            attrs = {
                "openinference.span.kind": "LLM",
                "llm.model_name": state.get("model_id", model_id),
                "llm.token_count.prompt": prompt_toks,
                "llm.token_count.completion": comp_toks,
                "llm.token_count.total": prompt_toks + comp_toks,
                "tenant_id": state.get("tenant_id", tenant_id),
                "tier": state.get("tier", tier),
                "model_id": state.get("model_id", model_id),
                "prompt_tokens": prompt_toks,
                "completion_tokens": comp_toks,
                "latency_ms": latency_ms,
                "fallback_triggered": bool(state.get("fallback_triggered", False)),
                "circuit_breaker_tripped": bool(state.get("circuit_breaker_tripped", False)),
            }
            for k, v in state.items():
                if k not in attrs:
                    attrs[k] = v
            _set_safe_attributes(span, attrs)


@contextmanager
def tool_span(
    tool_name: str,
    *,
    tenant_id: str = "default",
    extra: Optional[Dict[str, Any]] = None,
) -> Generator[Dict[str, Any], None, None]:
    """Context manager emitting an OpenInference `TOOL` span."""
    started = time.perf_counter()
    state: Dict[str, Any] = {
        "tenant_id": tenant_id,
        "tool.name": tool_name,
        "fallback_triggered": False,
        "circuit_breaker_tripped": False,
        **(extra or {}),
    }
    with _telemetry_manager.tracer.start_as_current_span(f"tool.{tool_name}") as span:
        try:
            yield state
        finally:
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            attrs = {
                "openinference.span.kind": "TOOL",
                "tool.name": tool_name,
                "tenant_id": state.get("tenant_id", tenant_id),
                "latency_ms": latency_ms,
                "fallback_triggered": bool(state.get("fallback_triggered", False)),
                "circuit_breaker_tripped": bool(state.get("circuit_breaker_tripped", False)),
            }
            for k, v in state.items():
                if k not in attrs:
                    attrs[k] = v
            _set_safe_attributes(span, attrs)


@contextmanager
def chain_span(
    node_name: str,
    *,
    tenant_id: str = "default",
    extra: Optional[Dict[str, Any]] = None,
) -> Generator[Dict[str, Any], None, None]:
    """Context manager emitting an OpenInference `CHAIN` span for workflow nodes."""
    started = time.perf_counter()
    state: Dict[str, Any] = {
        "tenant_id": tenant_id,
        "workflow.node": node_name,
        "fallback_triggered": False,
        "circuit_breaker_tripped": False,
        **(extra or {}),
    }
    with _telemetry_manager.tracer.start_as_current_span(f"workflow.{node_name}") as span:
        try:
            yield state
        finally:
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            attrs = {
                "openinference.span.kind": "CHAIN",
                "workflow.node": node_name,
                "tenant_id": state.get("tenant_id", tenant_id),
                "latency_ms": latency_ms,
                "fallback_triggered": bool(state.get("fallback_triggered", False)),
                "circuit_breaker_tripped": bool(state.get("circuit_breaker_tripped", False)),
            }
            for k, v in state.items():
                if k not in attrs:
                    attrs[k] = v
            _set_safe_attributes(span, attrs)
