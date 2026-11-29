"""docs/36 §22: /v1/answer budget follows what a slow non-streaming provider declares."""

from __future__ import annotations

from app.api.v1.answer import _provider_answer_budget
from app.core.budget import create_budget_for_route
from app.llm.gateway import provider_answer_budget
from app.llm.providers import LLM_PROVIDER_PRESETS


def test_pollinations_declares_a_longer_answer_budget():
    assert LLM_PROVIDER_PRESETS["pollinations"].answer_budget_s == 20.0
    assert provider_answer_budget("pollinations") == 20.0
    assert provider_answer_budget("openai") is None  # streaming providers keep the default
    assert provider_answer_budget("no-such-provider") is None


def test_route_budget_extends_total_but_not_stage_caps():
    default = create_budget_for_route("answer")
    slow = create_budget_for_route("answer", min_total_s=20.0)
    assert default.total_timeout_s == 12.0 and slow.total_timeout_s == 20.0
    assert slow.stage_caps == default.stage_caps == {"search": 3.5, "scrape": 5.0}
    # Never shorter than the route default.
    assert create_budget_for_route("answer", min_total_s=5.0).total_timeout_s == 12.0


def test_request_timeout_ms_wins_over_the_provider_budget():
    b = create_budget_for_route("answer", timeout_ms=8000, min_total_s=20.0)
    assert b.total_timeout_s == 8.0


class _Gw:
    def __init__(self, value=None, boom=False):
        self._value, self._boom = value, boom

    def answer_budget_s(self):
        if self._boom:
            raise RuntimeError("resolve failed")
        return self._value


def test_endpoint_helper_is_fail_open():
    assert _provider_answer_budget(_Gw(20.0)) == 20.0
    assert _provider_answer_budget(_Gw(None)) is None
    assert _provider_answer_budget(_Gw(boom=True)) is None
    assert _provider_answer_budget(object()) is None
