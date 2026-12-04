"""docs/37 B1/B2: Lite security before any LLM gateway token reaches .env.lbs.

B1 - DNS rebinding: a loopback server answers only to its own Host names.
B2 - anonymous is never admin for LLM configuration and briefings; a real admin key is,
     even with AUTH_ENABLED=false; the public provider list never carries the token.
"""

from __future__ import annotations

import httpx
import pytest

from app.config import get_settings
from app.core.auth import create_key, reset_rate_limit_windows
from app.core.middleware import allowed_host_set, host_allowed
from app.db.bootstrap import ensure_schema
from app.db.session import dispose_engine
from app.llm.providers import get_runtime_llm_store
from app.main import create_app

FAKE_TOKEN = "tok-test-ABC123-not-a-real-gateway-token-xyz"


def _hdr(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


# --------------------------------------------------------------------------------------
# B1 - Host allowlist
# --------------------------------------------------------------------------------------


def test_allowed_host_set_defaults():
    hosts = allowed_host_set("127.0.0.1", 8000, "", test=False)
    assert hosts == {"127.0.0.1", "localhost", "[::1]"}
    # Review P3-2: hostname match - a port that differs from API_PORT is no outage ...
    for ok in ("127.0.0.1:8000", "127.0.0.1:9999", "localhost:8000", "[::1]:8000", "localhost"):
        assert host_allowed(ok, hosts), ok
    # ... while a rebinding name is refused whatever the port.
    for bad in ("evil.example:8000", "evil.example", "127.0.0.1.evil.example:8000", "testserver"):
        assert not host_allowed(bad, hosts), bad
    # An explicit host:port entry stays exact.
    assert host_allowed("localhost:8000", {"localhost:8000"})
    assert not host_allowed("localhost:9000", {"localhost:8000"})
    assert allowed_host_set("0.0.0.0", 8000, "", test=False) == set()  # proxy/Docker bind  # nosec B104
    assert allowed_host_set("0.0.0.0", 8000, "api.example:443", test=False) == {  # nosec B104
        "api.example:443"
    }
    assert allowed_host_set("127.0.0.1", 8000, "", test=True) == set()  # explicit only in tests
    assert allowed_host_set("127.0.0.1", 8000, "localhost:8000", test=True) == {"localhost:8000"}


@pytest.fixture
def strict_host_app(monkeypatch):
    monkeypatch.setenv("ALLOWED_HOSTS", "127.0.0.1:8000,localhost:8000")
    get_settings.cache_clear()
    yield create_app()
    get_settings.cache_clear()


@pytest.mark.parametrize("path", ["/v1/llm/providers", "/healthz", "/", "/metrics"])
async def test_foreign_host_is_refused_before_any_route(strict_host_app, path):
    transport = httpx.ASGITransport(app=strict_host_app, client=("127.0.0.1", 5555))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as c:
        r = await c.get(path, headers={"Host": "evil.example:8000"})
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "forbidden_host"
        # X-Forwarded-Host never vouches for a request.
        r = await c.get(
            path, headers={"Host": "evil.example:8000", "X-Forwarded-Host": "127.0.0.1:8000"}
        )
        assert r.status_code == 403


async def test_own_host_passes(strict_host_app):
    transport = httpx.ASGITransport(app=strict_host_app, client=("127.0.0.1", 5555))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as c:
        assert (await c.get("/v1/llm/providers")).status_code == 200
        r = await c.get("/v1/llm/providers", headers={"Host": "localhost:8000"})
        assert r.status_code == 200


# --------------------------------------------------------------------------------------
# B2 - admin key matrix
# --------------------------------------------------------------------------------------


@pytest.fixture(params=["true", "false"], ids=["anon-admin-on", "anon-admin-off"])
async def lite_env(request, tmp_path, monkeypatch):
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'sec.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("DEV_ANON_ADMIN", request.param)
    monkeypatch.setenv("ENGINE_STORE_BACKEND", "memory")
    monkeypatch.setenv("SEARXNG_ENABLED", "false")
    monkeypatch.setenv("LLM_PROVIDER", "custom")
    monkeypatch.setenv("CUSTOM_LLM_BASE_URL", "http://127.0.0.1:8001/v1/llm-gateway")
    monkeypatch.setenv("CUSTOM_LLM_API_KEY", FAKE_TOKEN)
    get_settings.cache_clear()
    get_runtime_llm_store().reset()
    await dispose_engine()
    await ensure_schema()
    reset_rate_limit_windows()
    yield request.param
    get_runtime_llm_store().reset()
    await dispose_engine()
    get_settings.cache_clear()


_ADMIN_ONLY = [
    ("GET", "/v1/llm/config", None),
    ("PATCH", "/v1/llm/config", {"provider": "pollinations"}),
    ("POST", "/v1/llm/config/reset", None),
    ("PATCH", "/v1/llm/council/endpoints", {"endpoints": ["pollinations:openai-fast"]}),
    ("POST", "/v1/llm/dream-rsi/reset", None),
    ("POST", "/v1/briefings/no_such_channel", None),
    (
        "POST",
        "/v1/llm/test",
        {"llm": {"provider": "custom", "base_url": "http://127.0.0.1:9/v1", "api_key": "x"}},
    ),
]


async def test_llm_configuration_needs_a_real_admin_key(lite_env):
    user_key, _ = await create_key("sec_user", role="user", rate_limit_rpm=6000)
    admin_key, _ = await create_key("sec_admin", role="admin", rate_limit_rpm=6000)
    transport = httpx.ASGITransport(
        app=create_app(), raise_app_exceptions=False, client=("127.0.0.1", 7777)
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        for method, path, body in _ADMIN_ONLY:
            anon = await c.request(method, path, json=body)
            assert anon.status_code == 401, (path, anon.status_code, lite_env)
            bogus = await c.request(method, path, json=body, headers=_hdr("msk_bogus"))
            assert bogus.status_code == 401, (path, bogus.status_code)
            user = await c.request(method, path, json=body, headers=_hdr(user_key))
            assert user.status_code == 403, (path, user.status_code)
            admin = await c.request(method, path, json=body, headers=_hdr(admin_key))
            assert admin.status_code not in (401, 403), (path, admin.status_code, admin.text)


async def test_public_provider_list_never_carries_the_token(lite_env):
    transport = httpx.ASGITransport(app=create_app(), client=("127.0.0.1", 7777))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/v1/llm/providers")
    assert r.status_code == 200
    body = r.text
    assert FAKE_TOKEN not in body
    assert "masked_api_key" not in body
    custom = next(p for p in r.json()["providers"] if p["id"] == "custom")
    assert custom["configured"] is True
    assert r.json()["active"]["has_api_key"] is True


async def test_admin_key_works_on_admin_routes_with_auth_off(lite_env):
    """B3 enabler: with DEV_ANON_ADMIN=false the UI's admin key still opens require_admin."""
    admin_key, _ = await create_key("sec_admin2", role="admin", rate_limit_rpm=6000)
    transport = httpx.ASGITransport(
        app=create_app(), raise_app_exceptions=False, client=("127.0.0.1", 7777)
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        body = {"enabled": True}
        keyed = await c.patch("/v1/engines/wikipedia", json=body, headers=_hdr(admin_key))
        assert keyed.status_code == 200, keyed.text
        anon = await c.patch("/v1/engines/wikipedia", json=body)
        assert anon.status_code == (200 if lite_env == "true" else 403)
        # A stale/invalid key on a read route is ignored, never a new 401.
        stale = await c.get("/v1/llm/providers", headers=_hdr("msk_revoked_or_old"))
        assert stale.status_code == 200


async def test_keyed_caller_keeps_no_rate_limit_with_auth_off(lite_env, monkeypatch):
    """An integrated caller that always sent its key was unlimited with auth off; it must
    stay so (its key now only sets the role). Keyless callers get ANONYMOUS_RATE_LIMIT_RPM."""
    monkeypatch.setenv("ANONYMOUS_RATE_LIMIT_RPM", "2")
    get_settings.cache_clear()
    user_key, _ = await create_key("sec_lbs", role="user", rate_limit_rpm=1)
    transport = httpx.ASGITransport(
        app=create_app(), raise_app_exceptions=False, client=("127.0.0.1", 7777)
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        keyed = [
            (await c.get("/v1/llm/providers", headers=_hdr(user_key))).status_code for _ in range(5)
        ]
        anon = [(await c.post("/v1/search", json={"query": "x y"})).status_code for _ in range(5)]
    assert keyed == [200] * 5
    assert 429 in anon


async def test_strict_admin_routes_keep_rate_limit_when_auth_is_on(tmp_path, monkeypatch):
    """Review P2-1: with AUTH_ENABLED=true the strict admin gate still rate-limits."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'rl.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("DEV_ANON_ADMIN", "false")
    monkeypatch.setenv("ENGINE_STORE_BACKEND", "memory")
    monkeypatch.setenv("SEARXNG_ENABLED", "false")
    get_settings.cache_clear()
    await dispose_engine()
    await ensure_schema()
    reset_rate_limit_windows()
    admin_key, _ = await create_key("rl_admin", role="admin", rate_limit_rpm=1)
    transport = httpx.ASGITransport(
        app=create_app(), raise_app_exceptions=False, client=("127.0.0.1", 7777)
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        codes = [
            (await c.get("/v1/llm/config", headers=_hdr(admin_key))).status_code for _ in range(3)
        ]
    await dispose_engine()
    get_settings.cache_clear()
    assert codes[0] == 200 and 429 in codes[1:]
