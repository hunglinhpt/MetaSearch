"""docs/37 G2/G3: the LBS LLM gateway as provider ``custom``.

G2 - preset limits (3 concurrent / 20 s answer budget / 60,000 prompt chars), overridable
     per gateway via CUSTOM_LLM_*; a 429 + Retry-After from the gateway is ``overloaded``.
G3 - ``X-Muc-Dich`` carries the purpose of each call, only to the ``custom`` target.
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

import app.llm.gateway as gw_mod
from app.config import get_settings
from app.llm.gateway import (
    LLMGateway,
    LLMStatusError,
    current_llm_purpose,
    llm_breakers,
    provider_answer_budget,
    provider_max_inflight,
    provider_prompt_limit,
    purposed,
    with_purpose,
)
from app.llm.providers import LLMOverride

GATEWAY = "http://127.0.0.1:8001/v1/llm-gateway"


def _ok(text: str = "ok") -> httpx.Response:
    body = f"data: {json.dumps({'choices': [{'delta': {'content': text}}]})}\n\ndata: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


@pytest.fixture(autouse=True)
def custom_env(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "custom")
    monkeypatch.setenv("CUSTOM_LLM_BASE_URL", GATEWAY)
    monkeypatch.setenv("CUSTOM_LLM_API_KEY", "tok-test-gateway-0123456789abcdef")
    monkeypatch.setenv("CUSTOM_LLM_HEADERS", '{"X-Muc-Dich": "answer"}')
    monkeypatch.setenv("LLM_QUICK_MODEL", "lbs-quick")
    monkeypatch.setenv("LLM_ENDPOINT_POLICY", "open")
    get_settings.cache_clear()
    llm_breakers._breakers.clear()
    gw_mod._inflight_slots.clear()
    yield
    llm_breakers._breakers.clear()
    gw_mod._inflight_slots.clear()
    get_settings.cache_clear()


def _gateway(handler) -> LLMGateway:
    return LLMGateway(
        get_settings(),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        request_override=LLMOverride(provider="custom"),
        use_runtime_store=False,
    )


async def _drain(gw: LLMGateway, purpose: str | None = None) -> None:
    stream = gw.stream([{"role": "user", "content": "hi"}])
    if purpose:
        stream = purposed(purpose, stream)
    async for _ in stream:
        pass


# ---------------------------------------------------------------------------- G2


def test_custom_preset_limits_and_env_overrides(monkeypatch):
    assert provider_max_inflight("custom") == 3
    assert provider_answer_budget("custom") == 20.0
    assert provider_prompt_limit("custom") == 60_000
    monkeypatch.setenv("CUSTOM_LLM_MAX_INFLIGHT", "2")
    monkeypatch.setenv("CUSTOM_LLM_ANSWER_BUDGET_S", "45")
    monkeypatch.setenv("CUSTOM_LLM_MAX_PROMPT_CHARS", "0")  # 0 = no limit
    get_settings.cache_clear()
    assert provider_max_inflight("custom") == 2
    assert provider_answer_budget("custom") == 45.0
    assert provider_prompt_limit("custom") is None
    assert provider_max_inflight("pollinations") == 1  # other presets untouched


async def test_fourth_concurrent_call_queues_behind_three_slots():
    active = peak = 0

    async def handler(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.05)
        active -= 1
        return _ok()

    gw = _gateway(handler)
    await asyncio.gather(*(_drain(gw) for _ in range(4)))
    assert peak == 3 and not gw.is_scarce()


async def test_gateway_429_with_retry_after_is_overloaded_not_a_breaker_failure():
    def handler(request):
        return httpx.Response(429, headers={"Retry-After": "1"}, json={"error": "quota"})

    gw = _gateway(handler)
    t0 = time.monotonic()
    with pytest.raises(LLMStatusError) as info:
        await _drain(gw)
    err = info.value
    assert err.quota and err.code == "overloaded" and err.retry_after_s == 1.0
    # Same path as pollinations (docs/36 A0): repeated quota answers may pause calls, but
    # never past the gateway's own Retry-After - no escalating "dead provider" cooldown.
    breaker = llm_breakers.get("llm:custom")
    if breaker.state == "open":
        assert breaker.retry_at - t0 <= 1.0 + 30.0  # set from the last 429


# ---------------------------------------------------------------------------- G3


async def test_purpose_header_follows_the_call_site():
    seen: list[str | None] = []

    def handler(request):
        seen.append(request.headers.get("X-Muc-Dich"))
        assert request.headers["authorization"].startswith("Bearer ")
        return _ok()

    gw = _gateway(handler)
    await _drain(gw)  # no purpose -> the configured default stays
    await _drain(gw, "research")
    await with_purpose("briefing", _drain(gw))
    await _drain(gw, "not-a-purpose")  # unknown -> no override
    assert seen == ["answer", "research", "briefing", "answer"]
    assert current_llm_purpose() is None  # nothing leaked into this task


async def test_purpose_header_is_never_sent_to_third_party_providers(monkeypatch):
    seen: list[str | None] = []

    def handler(request):
        seen.append(request.headers.get("X-Muc-Dich"))
        return _ok()

    gw = LLMGateway(
        get_settings(),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        request_override=LLMOverride(provider="pollinations"),
        use_runtime_store=False,
    )
    await _drain(gw, "research")
    assert seen == [None]


async def test_purposed_does_not_leak_between_yields():
    async def fake_stream():
        for i in range(3):
            assert current_llm_purpose() == "council"  # set while the step runs
            yield i

    seen_outside = []
    async for _ in purposed("council", fake_stream()):
        seen_outside.append(current_llm_purpose())
    assert seen_outside == [None, None, None]
