"""docs/37 B4: a gateway token never appears in logs, error bodies, /v1/meta or /metrics."""

from __future__ import annotations

import logging

import httpx
import pytest
import structlog

import app.api.deps as deps
from app.config import get_settings
from app.core.errors import ErrorCode, MetaSearchError
from app.core.redact import RedactingFilter, redact_text, structlog_redactor
from app.llm.gateway import LLMUpstreamError
from app.main import create_app
from tests.test_api_v1 import FakeAdapter, FakeCache, FakeEmbedder, FakeScraper, _page, raw

TOKEN = "tok-test-ABC123-gateway-secret-value"


@pytest.fixture
def secret_env(monkeypatch):
    monkeypatch.setenv("CUSTOM_LLM_API_KEY", TOKEN)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_redact_text_covers_bearer_msk_query_and_configured_secrets(secret_env):
    text = (
        f"upstream 401: Authorization: Bearer {TOKEN} key msk_0123456789abcdef "
        f"url https://g.example/v1?key=AIzaSyDUMMY123&x=1 raw={TOKEN}"
    )
    out = redact_text(text)
    assert TOKEN not in out and "msk_0123456789abcdef" not in out
    assert "AIzaSyDUMMY123" not in out and "x=1" in out
    assert "Bearer ***" in out


def test_error_payload_is_redacted(secret_env):
    err = MetaSearchError(
        ErrorCode.UPSTREAM_ERROR, f"provider said: bad key {TOKEN}", details={"echo": TOKEN}
    )
    payload = str(err.to_payload("rid"))
    assert TOKEN not in payload


def test_structlog_and_stdlib_records_are_redacted(secret_env):
    event = structlog_redactor(None, "warning", {"event": "llm_upstream_error", "detail": TOKEN})
    assert TOKEN not in str(event)
    record = logging.LogRecord("httpx", logging.INFO, __file__, 1, "sent %s", (TOKEN,), None)
    RedactingFilter().filter(record)
    assert TOKEN not in record.getMessage()


class _LeakyGateway:
    """A provider whose error text echoes the credential back (seen in the wild)."""

    provider = "custom"

    async def stream(self, messages, **kwargs):
        raise LLMUpstreamError(f"gateway 401: invalid token {TOKEN}")
        yield  # pragma: no cover - make this an async generator


@pytest.fixture
def leaky_stack(secret_env, monkeypatch):
    from app.orchestration.engine_store import InMemoryEngineStore
    from app.retrieval.models import EngineConfig
    from app.retrieval.reranker import HeuristicReranker

    url = "https://docs.example/pg"
    adapter = FakeAdapter("fake", [raw(url)])
    store = InMemoryEngineStore({"fake": EngineConfig(id="fake", name="fake", category="general")})
    monkeypatch.setattr(deps, "get_engine_store", lambda: store)
    monkeypatch.setattr(deps, "build_adapters", lambda s: {"fake": adapter})
    monkeypatch.setattr(deps, "get_cache", lambda: FakeCache())
    monkeypatch.setattr(
        deps,
        "get_scraper",
        lambda: FakeScraper({url: _page(url, "PG", "# PG\n\nPostgres is relational.")}),
    )
    monkeypatch.setattr(deps, "get_gateway", lambda: _LeakyGateway())
    monkeypatch.setattr(deps, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(deps, "get_reranker", lambda: HeuristicReranker())
    deps.reset_pipelines()
    yield
    deps.reset_pipelines()


async def test_token_never_leaves_through_answer_meta_or_metrics(leaky_stack, capsys):
    structlog.reset_defaults()
    from app.core import logging as app_logging

    app_logging._configured = False
    app_logging.configure_logging()
    transport = httpx.ASGITransport(app=create_app(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        json_mode = await c.post("/v1/answer", json={"query": "postgres", "stream": False})
        sse_mode = await c.post("/v1/answer", json={"query": "postgres mvcc", "stream": True})
        meta = await c.get("/v1/meta")
        metrics = await c.get("/metrics")
    assert json_mode.status_code == 502
    assert "invalid token" in json_mode.text  # the message survives, only the secret goes
    for body in (json_mode.text, sse_mode.text, meta.text, metrics.text):
        assert TOKEN not in body
    captured = capsys.readouterr()
    assert TOKEN not in captured.out and TOKEN not in captured.err


def test_new_settings_object_is_never_served_stale_secrets(monkeypatch):
    """Review P2-2: cache keyed by the settings object itself, not by id()."""
    monkeypatch.setenv("CUSTOM_LLM_API_KEY", "tok-first-value-11111111")
    get_settings.cache_clear()
    assert "tok-first-value-11111111" not in redact_text("x tok-first-value-11111111")
    monkeypatch.setenv("CUSTOM_LLM_API_KEY", "tok-second-value-2222222")
    get_settings.cache_clear()
    assert "tok-second-value-2222222" not in redact_text("y tok-second-value-2222222")
    get_settings.cache_clear()


def test_runtime_council_endpoint_keys_are_redacted():
    """Review P2-3: keys sent with PATCH /v1/llm/council/endpoints are secrets too."""
    from app.llm.providers import LLMOverride, get_runtime_llm_store

    store = get_runtime_llm_store()
    store.set_council_endpoints(
        [
            LLMOverride(
                provider="custom",
                base_url="https://llm.example.com/v1",
                api_key="council-key-ZZZ999",
            )
        ]
    )
    try:
        assert "council-key-ZZZ999" not in redact_text("panelist failed: council-key-ZZZ999")
    finally:
        store.set_council_endpoints(None)


def test_loggers_with_their_own_handlers_are_redacted(secret_env):
    """Review P3-1: uvicorn loggers bypass root handlers; the record factory covers them."""
    from app.core.redact import install_record_factory

    install_record_factory()
    record = logging.getLogger("uvicorn.error").makeRecord(
        "uvicorn.error", logging.INFO, __file__, 1, "GET /v1/x?key=%s", (TOKEN,), None
    )
    assert TOKEN not in record.getMessage()
