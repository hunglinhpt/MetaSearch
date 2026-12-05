"""W7 (LBS measurement 05/12): the LBS gateway as primary, pollinations as fallback.

MS-1 - models named for the primary provider (LLM_QUICK_MODEL / LLM_REPORT_MODEL =
       lbs-*) must never be sent to the fallback provider (pollinations 404).
MS-2 - research reports get their own per-call timeout on the custom gateway, and a
       fallback whose prompt cap is below the prompt is refit (fewer sources) or skipped,
       never sent a certain 413.
"""

from __future__ import annotations

import json

import httpx
import pytest

import app.llm.gateway as gw_mod
from app.config import get_settings
from app.llm.gateway import (
    LLMGateway,
    LLMStatusError,
    llm_breakers,
    prompt_chars,
    provider_prompt_limit,
    provider_report_timeout,
)
from app.llm.providers import LLMOverride, resolve_llm_target
from app.llm.router import LLMInferenceRouter

GATEWAY = "http://127.0.0.1:8001/v1/llm-gateway"


def _ok(text: str = "ok") -> httpx.Response:
    body = f"data: {json.dumps({'choices': [{'delta': {'content': text}}]})}\n\ndata: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


@pytest.fixture(autouse=True)
def lbs_env(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "custom")
    monkeypatch.setenv("CUSTOM_LLM_BASE_URL", GATEWAY)
    monkeypatch.setenv("CUSTOM_LLM_API_KEY", "tok-test-gateway-0123456789abcdef")
    monkeypatch.setenv("LLM_QUICK_MODEL", "lbs-quick")
    monkeypatch.setenv("LLM_REPORT_MODEL", "lbs-report")
    monkeypatch.setenv("LLM_FALLBACK_PROVIDER", "pollinations")
    monkeypatch.setenv("LLM_AUTO_FALLBACK", "false")
    monkeypatch.setenv("LLM_ENDPOINT_POLICY", "open")
    get_settings.cache_clear()
    llm_breakers._breakers.clear()
    gw_mod._inflight_slots.clear()
    gw_mod._learned_prompt_limits.clear()
    yield
    llm_breakers._breakers.clear()
    gw_mod._inflight_slots.clear()
    gw_mod._learned_prompt_limits.clear()
    get_settings.cache_clear()


def _gateway(handler) -> LLMGateway:
    return LLMGateway(
        get_settings(),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        use_runtime_store=False,
    )


def _big_messages(chars: int) -> list[dict[str, str]]:
    return [{"role": "system", "content": "sys"}, {"role": "user", "content": "x" * chars}]


# ---------------------------------------------------------------------------- MS-1


def test_env_models_belong_to_the_primary_provider_only():
    settings = get_settings()
    primary = resolve_llm_target(settings)
    assert (primary.provider, primary.quick_model, primary.report_model) == (
        "custom",
        "lbs-quick",
        "lbs-report",
    )
    fallback = resolve_llm_target(settings, request_override=LLMOverride(provider="pollinations"))
    assert (fallback.quick_model, fallback.report_model) == ("openai", "openai-fast")
    # an explicit model on the override still wins
    named = resolve_llm_target(
        settings, request_override=LLMOverride(provider="pollinations", model="openai")
    )
    assert named.report_model == "openai"


@pytest.mark.parametrize("task, expected", [("answer", "openai"), ("report", "openai-fast")])
def test_fallback_candidate_runs_its_own_model(task, expected):
    settings = get_settings()
    target = resolve_llm_target(settings)
    combo = LLMInferenceRouter(settings).build_combo(
        target,
        "lbs-report",
        task=task,
        # a runtime/request model names the PRIMARY provider's model
        runtime_override=LLMOverride(model="lbs-report"),
    )
    assert [(t.provider, m) for t, m in combo] == [
        ("custom", "lbs-report"),
        ("pollinations", expected),
    ]


async def test_lbs_down_answers_through_pollinations_with_a_pollinations_model():
    """G1 acceptance: gateway not ready (503) => the answer still comes, via pollinations."""
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((request.url.host, body["model"]))
        if request.url.host == "127.0.0.1":
            return httpx.Response(503, json={"error": "gateway not ready"})
        return _ok("from pollinations")

    gw = _gateway(handler)
    out = [d.text async for d in gw.stream(_big_messages(100), model="lbs-quick") if d.text]
    assert out == ["from pollinations"]
    assert seen[0] == ("127.0.0.1", "lbs-quick")
    assert seen[-1][1] == "openai"  # never "lbs-quick" / "lbs-report" to pollinations


# ---------------------------------------------------------------------------- MS-2


def test_report_timeout_for_the_custom_gateway(monkeypatch):
    assert provider_report_timeout("custom") == 120.0
    assert provider_report_timeout("pollinations") is None
    monkeypatch.setenv("CUSTOM_LLM_REPORT_TIMEOUT_S", "150")
    get_settings.cache_clear()
    assert provider_report_timeout("custom") == 150.0
    monkeypatch.setenv("CUSTOM_LLM_REPORT_TIMEOUT_S", "0")  # 0 = REQUEST_TIMEOUT_S
    get_settings.cache_clear()
    assert provider_report_timeout("custom") is None


@pytest.mark.parametrize("task, expected", [("report", 120.0), ("answer", 30.0)])
async def test_report_calls_get_the_long_per_call_timeout(task, expected):
    timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"]["read"])
        return _ok()

    gw = _gateway(handler)
    async for _ in gw.stream(_big_messages(10), model="lbs-report", task=task):
        pass
    assert timeouts == [expected]


async def test_fallback_with_a_smaller_cap_gets_a_refit_prompt():
    big = _big_messages(40_000)  # fits custom (60,000), not pollinations (16,000)
    assert prompt_chars(big) > provider_prompt_limit("pollinations")
    sent: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent[request.url.host] = prompt_chars(body["messages"])
        if request.url.host == "127.0.0.1":
            raise httpx.ReadTimeout("lbs-report thinking", request=request)
        return _ok("short report")

    calls: list[int] = []

    def refit(limit: int) -> list[dict[str, str]]:
        calls.append(limit)
        return _big_messages(limit // 2)

    gw = _gateway(handler)
    out = [
        d.text
        async for d in gw.stream(big, model="lbs-report", task="report", fit_to=refit)
        if d.text
    ]
    assert out == ["short report"]
    assert calls == [provider_prompt_limit("pollinations")]
    assert sent["127.0.0.1"] == prompt_chars(big)
    assert sent["text.pollinations.ai"] <= provider_prompt_limit("pollinations")


async def test_fallback_that_cannot_take_the_prompt_is_never_called():
    big = _big_messages(40_000)
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "127.0.0.1":
            raise httpx.ReadTimeout("lbs-report thinking", request=request)
        return httpx.Response(413, text="16,000 characters max")  # pragma: no cover

    gw = _gateway(handler)
    with pytest.raises(gw_mod.LLMTimeoutError):  # the real failure, not a synthetic 413
        async for _ in gw.stream(big, model="lbs-report", task="report"):
            pass
    assert hosts == ["127.0.0.1"]  # no certain-413 call to pollinations


async def test_only_an_oversized_prompt_reports_payload_too_large():
    """No candidate could take the prompt at all: the caller sees a 413 it can shrink on."""
    gw_mod._learned_prompt_limits["custom"] = 1_000
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        hosts.append(request.url.host)
        return _ok()

    gw = _gateway(handler)
    with pytest.raises(LLMStatusError) as info:
        async for _ in gw.stream(_big_messages(40_000), model="lbs-report"):
            pass
    assert info.value.payload_too_large
    assert hosts == []
