"""Shared test fixtures.

Environment variables are set *before* ``app`` is imported because
``get_settings()`` is ``lru_cache``d.
"""

from __future__ import annotations

import os
import socket

os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("DEV_ANON_ADMIN", "true")  # loopback test rig: anon reaches admin endpoints
os.environ.setdefault("LOG_LEVEL", "WARNING")
os.environ.setdefault("LOG_JSON", "false")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/15")
os.environ.setdefault("SEARXNG_URL", "http://localhost:8080")
os.environ.setdefault("LLM_PROVIDER", "none")

import pytest
from fastapi.testclient import TestClient

from app.api.deps import reset_pipelines
from app.config import get_settings
from app.main import create_app

_PUBLIC_TEST_IP = "93.184.216.34"


@pytest.fixture(autouse=True)
def fake_dns(request, monkeypatch):
    """Resolve every hostname to a public IP so SSRF/scrape tests stay offline.

    Individual tests may re-patch ``socket.getaddrinfo`` to simulate private
    DNS responses; their patch wins because it runs after this fixture.
    Integration tests talk to the real compose stack, so they keep real DNS.
    """
    if "integration" in request.node.path.parts:
        return

    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (_PUBLIC_TEST_IP, port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


@pytest.fixture(autouse=True)
def _reset_pipelines():
    from app.api import deps
    from app.api.v1.market import clear_sentiment_cache
    from app.llm.key_validator import get_provider_health_tracker
    from app.orchestration.persist_queue import discard_persist_queue
    from app.orchestration.skill_orchestrator import get_task_observer
    from app.retrieval.memory import reset_recall_backoff

    saved_deps = {
        name: getattr(deps, name) for name in deps.__all__ if name.startswith(("get_", "build_"))
    }
    discard_persist_queue()
    clear_sentiment_cache()
    get_provider_health_tracker().reset()
    get_task_observer().reset()
    reset_recall_backoff()
    reset_pipelines()
    yield
    discard_persist_queue()
    clear_sentiment_cache()
    get_provider_health_tracker().reset()
    get_task_observer().reset()
    reset_recall_backoff()
    for name, orig in saved_deps.items():
        setattr(deps, name, orig)
    reset_pipelines()


@pytest.fixture(scope="session")
def settings():
    return get_settings()


@pytest.fixture
def client() -> TestClient:
    with TestClient(create_app()) as test_client:
        yield test_client


def grant_admin(application):
    """docs/37 B2: LLM-configuration and briefing routes require a real admin key
    (``require_admin_key``). Functional tests of those routes grant an admin context;
    the 401/403/200 matrix itself is tested with real keys in test_v48_lite_security.py."""
    from app.core.auth import AuthContext, require_admin_key

    async def _admin() -> AuthContext:
        return AuthContext(key_id="test-admin", name="test-admin", role="admin", rate_limit_rpm=0)

    application.dependency_overrides[require_admin_key] = _admin
    return application


def revoke_admin(application) -> None:
    from app.core.auth import require_admin_key

    application.dependency_overrides.pop(require_admin_key, None)
