"""Search + answer pipelines (docs/03-search-pipeline.md, 11 stages).

The answer pipeline is a single async generator of ``(event, data)`` tuples so
/v1/answer can serve both JSON (consume + reduce) and SSE (forward) from the
same code path. One slow engine never fails the request: partial results win.

Phase 2 adds: L1/L2 cache lookups, per-engine health recording, the rerank
stage and cached-answer replay.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import re
import time
import unicodedata
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select

from app.cache import (
    CacheClient,
    answer_cache_key,
    deserialize_results,
    search_cache_key,
    search_ttl_s,
    serialize_results,
)
from app.config import Settings
from app.core.auth import current_api_key_id
from app.core.budget import get_current_budget
from app.core.errors import ErrorCode, MetaSearchError
from app.core.logging import get_logger
from app.core.metrics import (
    CACHE_EVENTS,
    ENGINE_CALLS,
    ENGINE_LATENCY,
    OFF_TOPIC_DROPPED,
    SAFE_SEARCH_DROPPED,
    STAGE_DURATION,
)
from app.core.offload import run_cpu
from app.core.singleflight import SingleFlight
from app.db.base import EMBEDDING_DIM
from app.db.models import Answer, SemanticCache
from app.db.session import get_sessionmaker
from app.extraction.chunker import Chunk, chunk_markdown
from app.extraction.scraper import PageContent, PageFailure, Scraper
from app.llm.citations import ClaimCheck, check_claims, grounding_summary, validate_citations
from app.llm.compressor import compress_chunks
from app.llm.embeddings import EmbeddingClient, EmbeddingError
from app.llm.gateway import (
    LLMError,
    LLMGateway,
    LLMStatusError,
    Usage,
    prompt_chars,
    purposed,
    record_usage,
    with_purpose,
)
from app.llm.prompts import (
    SYSTEM_PROMPT,
    answer_language,
    build_context,
    build_domain_system_prompt,
    build_messages,
    render_context,
)
from app.llm.providers import LLMOverride
from app.llm.tokens import make_counter
from app.orchestration import persist
from app.orchestration.skill_orchestrator import get_task_observer, select_skill
from app.retrieval.adapters.base import SearchAdapter
from app.retrieval.boosts import load_boosts, rules_signature
from app.retrieval.canonical import canonicalize
from app.retrieval.memory import (
    load_memory_boosts,
    recall_context_for_query,
    record_observation_fire_and_forget,
    record_query_fire_and_forget,
)
from app.retrieval.merger import diversity_cap, merge
from app.retrieval.models import EngineConfig, EngineStatus, RawResult, ScoredResult
from app.retrieval.query_expansion import expand_query, expansion_signature, parse_variants
from app.retrieval.relevance_gate import drop_off_topic
from app.retrieval.reranker import Reranker, RerankerUnavailable, heuristic_order
from app.retrieval.router import classify_complexity, extract_implicit_freshness_days
from app.retrieval.safety import is_adult
from app.retrieval.scoring import heuristic_chunk_score
from app.retrieval.vn_tickers import _VIET_STOCK_STOP_WORDS, is_vn_ticker

logger = get_logger(__name__)

Event = tuple[str, dict]
OnEvent = Callable[[Event], None] | None

_background_tasks: set[asyncio.Task[None]] = set()

_QUANT_ADAPTERS = frozenset({"viet_stock", "stooq", "yahoo_finance", "sec_edgar", "fengshui"})

_DOLLAR_TICKER_RE = re.compile(r"\$[a-zA-Z]{1,6}\b")

_BIOMED_QUERY_RE = re.compile(
    r"\b(?:clinical|trial|medical|disease|patient|protein|gene|genomic|drug|therapy|"
    r"cancer|virus|vaccine|pubmed|europepmc|pmid|pmcid)\b|y\s+tế|bệnh\s|thuốc\s|lâm\s+sàng",
    re.IGNORECASE,
)


def _has_vn_ticker(query: str) -> bool:
    for word in re.findall(r"\b[A-Za-z0-9]{3}\b", query):
        up = word.upper()
        if up in _VIET_STOCK_STOP_WORDS:
            if up == "GAS" and word == "GAS":
                return True
            continue
        # Only treat bare 3-char words as tickers when uppercase (avoid "nha", "hay", "sam")
        if word.isupper() and is_vn_ticker(up):
            return True
    return False


# Pass 1 P2: process-local memo of LLM query-expansion variants (10-min TTL).
# Bounded by expiry + a soft cap of 256 keys (amortized cleanup).
_EXPANSION_MEMO: dict[str, tuple[float, list[str]]] = {}


def infer_categories_from_query(query: str, *, news: bool = False) -> set[str]:
    """Automatically infer vertical categories from unambiguous domain signals in ``query``."""
    inferred: set[str] = set()
    if news:
        inferred.add("news")
    q = query.lower()
    if len(q) < 3:
        return inferred

    def _has_term(terms) -> bool:
        # Word-boundary match for ASCII terms so short tickers/abbreviations do
        # not substring-match inside other words ("nav" in "navigation",
        # "eps" in "steps"). Boundaries only apply where the term itself starts/
        # ends with an ASCII word char, so "doi:" still matches "doi:10..." and
        # Vietnamese phrases keep plain substring semantics.
        for t in terms:
            pre = r"(?<![a-z0-9])" if t[0].isascii() and t[0].isalnum() else ""
            post = r"(?![a-z0-9])" if t[-1].isascii() and t[-1].isalnum() else ""
            if re.search(pre + re.escape(t) + post, q):
                return True
        return False

    fin_terms = (
        "cổ phiếu",
        "chứng khoán",
        "bctc",
        "báo cáo tài chính",
        "cổ tức",
        "thị giá",
        "vốn hóa",
        "p/e",
        "p/b",
        "eps",
        "roe",
        "roa",
        "ebitda",
        "fibonacci",
        "ichimoku",
        "altman",
        "piotroski",
        "beneish",
        "camels",
        "nim",
        "casa",
        "vn-index",
        "vnindex",
        "hsx",
        "hnx",
        "hose",
        "upcom",
        "trao tay",
        "cổ đông",
        "10-k",
        "10-q",
        "sec edgar",
        "yahoo finance",
        "giá vàng",
        "lợi suất",
        "treasury yield",
        "kế hoạch kinh doanh",
        "kết quả kinh doanh",
        "pháp y tài chính",
        "lợi nhuận",
        "doanh thu",
        "định giá",
        "lãi suất",
        "lạm phát",
        "tỷ giá",
        "gdp",
        "earnings",
        "valuation",
        "dividend",
        "market cap",
        "fed rate",
        "stock price",
    )
    if _has_term(fin_terms) or _DOLLAR_TICKER_RE.search(q) or _has_vn_ticker(query):
        inferred.add("financial")

    ref_terms = (
        "là gì",
        "định nghĩa",
        "tiểu sử",
        "lịch sử",
        "what is",
        "who is",
        "definition",
        "wikipedia",
    )
    if _has_term(ref_terms):
        inferred.add("reference")

    fengshui_terms = (
        "phong thủy",
        "bát trạch",
        "cung mệnh",
        "can chi",
        "ngũ hành",
        "sinh khí",
        "tử vi",
        "hướng nhà",
        "tuổi làm ăn",
        "tam hợp",
        "tứ hành xung",
        "mệnh kim",
        "mệnh mộc",
        "mệnh thủy",
        "mệnh hỏa",
        "mệnh thổ",
    )
    if _has_term(fengshui_terms):
        inferred.add("fengshui")

    news_terms: tuple[str, ...] = (
        "tin tức",
        "thời sự",
        "mới nhất",
        "breaking news",
        "bản tin hôm nay",
    )
    if _has_term(news_terms):
        inferred.add("news")

    acad_terms: tuple[str, ...] = (
        "arxiv",
        "pubmed",
        "semanticscholar",
        "clinical trial",
        "nghiên cứu lâm sàng",
        "peer-reviewed",
        "luận văn",
        "citation",
        "benchmark",
    )
    if _has_term(acad_terms):
        inferred.add("academic")

    dev_terms = (
        "stackoverflow",
        "stackexchange",
        "stack exchange",
        "github repo",
        "huggingface",
        "traceback",
        "stacktrace",
        "syntaxerror",
        "typeerror",
        "nullpointerexception",
        "hacker news",
        "news.ycombinator",
        "python",
        "typescript",
        "javascript",
        "fastapi",
        "postgresql",
        "postgres",
        "redis",
        "docker",
        "kubernetes",
        "golang",
        "algorithm",
        "thuật toán",
        "microservices",
        "dijkstra",
        "rag",
    )
    if _has_term(dev_terms):
        inferred.add("developer")

    # v2.4.0 global (docs/19): social networks & forums
    social_terms = (
        "reddit",
        "twitter",
        "x.com",
        "tweet",
        "mastodon",
        "bluesky",
        "bsky",
        "linkedin",
        "facebook",
        "instagram",
        "tiktok",
        "youtube",
        "telegram",
        "discord",
        "forum",
        "diễn đàn",
        "thảo luận",
        "ý kiến cộng đồng",
        "hacker news",
        "news.ycombinator",
    )
    if _has_term(social_terms):
        inferred.add("social")

    # v2.4.0 global: scholarly sources beyond arxiv/pubmed
    acad_terms += (
        "doi:",
        "doi.org",
        "openalex",
        "crossref",
        "europe pmc",
        "europepmc",
        "ssrn",
        "dblp",
        "semantic scholar",
        "google scholar",
        "journal",
        "tạp chí",
        "preprint",
        "peer review",
        "meta-analysis",
        "systematic review",
        "research paper",
        "bài báo khoa học",
    )
    if _has_term(acad_terms):
        inferred.add("academic")

    # v2.4.0 global: fund/institutional research signals
    global_fin_terms = (
        "etf",
        "nav",
        "13f",
        "prospectus",
        "fact sheet",
        "morningstar",
        "seeking alpha",
        "reuters",
        "bloomberg",
        "imf",
        "world bank",
        "oecd",
        "bis",
        "ecb",
        "federal reserve",
        "the fed",
        "fred",
        "13f filing",
        "annual report",
        "báo cáo thường niên",
        "quỹ đầu tư",
        "mutual fund",
        "hedge fund",
        "pension fund",
        "sovereign wealth",
    )
    if _has_term(global_fin_terms):
        inferred.add("financial")

    # v2.4.0 global: world news signals (English included)
    news_terms += (
        "gdelt",
        "world news",
        "global news",
        "international news",
        "breaking",
        "hôm nay",
        "tuần này",
        "today",
        "latest",
        "headlines",
        "giá xăng",
        "thời tiết",
    )
    if _has_term(news_terms):
        inferred.add("news")

    return inferred


@dataclass(slots=True)
class SearchParams:
    query: str
    lang: str | None = None
    k: int = 10
    engines: list[str] | None = None
    categories: list[str] = field(default_factory=lambda: ["general"])
    freshness_days: int | None = None
    include_snippets: bool = True
    news: bool = False
    timeout_ms: int | None = None
    # Applied after the search (and its cache), so filtered and unfiltered calls share one
    # fan-out. A filter that removes every result marks the outcome incomplete, not empty.
    include_domains: list[str] | None = None
    exclude_domains: list[str] | None = None
    # Caller-bounded acceptable staleness (seconds) — opens the DAT-10
    # financial-cache valve with ttl = min(answer_ttl, max_age_s).
    max_age_s: int | None = None
    # Audit Pass 1 P1: research sub-queries must not pay the adaptive-router
    # deep escalation (IRCoT reformulations are always long -> "deep") nor the
    # per-sub-query LLM expansion — both amplify cost ~10x per research run.
    skip_router: bool = False
    expansion: bool = True
    # docs/19 W4: deep=True → fan out to ALL enabled engines, ignoring the
    # category filter, so "deepest possible" search is one flag away.
    deep: bool = False
    # v2.5 (docs/20): personalization/fusion signatures folded into the cache
    # key so boosted or expanded searches never share another caller's entry.
    boosts_sig: str = ""
    expansion_sig: str = ""
    expansion_variants: tuple[str, ...] = ()
    # materialized BoostRule objects (not serialized; sig above covers the cache key)
    boost_rules: tuple[Any, ...] = ()
    # v2.5 P0-7: agent extras requested on /v1/search (contents/highlights/answer).
    include_fields: tuple[str, ...] = ()
    # docs/20 P1-6: search within a Space (slug, owner-scoped). Domain scope is
    # applied post-cache via include_domains; pinned URLs via boosts_sig.
    space: str | None = None
    # docs/20 P1-5: set False for synthetic sub-queries (research loop) so the
    # memory log only contains real user queries.
    record_memory: bool = True
    # docs/20 P2-4: online interleaving — deterministic variant ("a"|"b") and
    # its signature (folded into the cache key so variants never share entries).
    interleave_variant: str = ""
    interleave_sig: str = ""


@contextlib.contextmanager
def _stage(name: str):
    """Observe how long one pipeline stage took, also when it raises."""
    started = time.perf_counter()
    try:
        yield
    finally:
        STAGE_DURATION.labels(stage=name).observe(time.perf_counter() - started)


def _norm_domain(domain: str) -> str:
    d = domain.strip().lower().rstrip(".")
    return d[4:] if d.startswith("www.") else d


def _semantic_cacheable(params: SearchParams) -> bool:
    """Audit round 10 P1: financial/news answers must not enter the 7-day L2
    semantic cache (the row carries no freshness metadata — a near-identical
    future query would replay stale quantitative content)."""
    inferred = set(params.categories or [])
    if inferred == {"general"} or params.news:
        inferred |= infer_categories_from_query(params.query, news=params.news)
    return not (params.news or "financial" in inferred or "news" in inferred)


def _has_domain_filter(params: SearchParams) -> bool:
    return bool(
        getattr(params, "include_domains", None) or getattr(params, "exclude_domains", None)
    )


def _domain_in(host: str, wanted: list[str]) -> bool:
    h = _norm_domain(host)
    return any(h == w or h.endswith("." + w) for w in wanted)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _age_s(value: datetime | None) -> int | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return max(0, int((datetime.now(UTC) - value).total_seconds()))


# docs/36 S6: engine families a deep search always fans out to; the others
# (news, academic, financial, developer, social, fengshui) join only on intent —
# news via inferred time words / news=true / freshness_days, academic via
# scholarly terms. 26/11 eval: an always-on academic family put arxiv/doi.org
# on top of "review MacBook Air" and "so sánh machine learning và deep learning".
_DEEP_BROAD_CATEGORIES = frozenset({"general", "reference"})
# docs/36 W2: a Lite-fallback engine (joined without matching the query's intent)
# contributes at most this many results — 26/11 eval: google_news wrappers took
# 10/10 slots for "review laptop MacBook Air M4 2026 có nên mua".
_FALLBACK_MAX_RESULTS = 3
# docs/36 E1: engines filed under another family that an intent still needs —
# fin_rss is a financial news wire ("news"), and a financial question without
# it lost its on-topic VnExpress/VnEconomy results (strict VI hit@5 0.22 -> 0.16).
_INTENT_EXTRA_ENGINES: dict[str, frozenset[str]] = {"financial": frozenset({"fin_rss"})}


def _intent_extras(families: set[str] | frozenset[str]) -> set[str]:
    return {eid for fam in families for eid in _INTENT_EXTRA_ENGINES.get(fam, ())}


# Vietnamese letters outside ASCII (đ, ơ, ư, ă, â, ê, ô + tone marks).
_VI_LETTER_RE = re.compile(r"[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]")


def _looks_vietnamese(query: str, lang: str | None) -> bool:
    code = (lang or "").split("-")[0].lower().strip()
    if code and code not in ("auto", "all"):
        return code == "vi"
    return bool(_VI_LETTER_RE.search(query.lower()))


_INCOMPLETE_ENGINE_STATUSES = frozenset(
    {"error", "timeout", "circuit_broken", "local_overload", "skipped_breaker", "cancelled"}
)


def _has_incomplete_status(statuses: list[EngineStatus]) -> bool:
    return any(s.status in _INCOMPLETE_ENGINE_STATUSES for s in statuses)


# docs/36 S5: engines known to be unavailable before the query ran. "quarantined"
# (rate-based, long-lived) never makes a response incomplete — the query got every
# engine expected to answer; "skipped_breaker" (transient) still does.
DEGRADED_ENGINE_STATUSES = frozenset({"quarantined", "skipped_breaker"})


def degraded_engines(statuses: list[EngineStatus]) -> list[dict[str, str | None]]:
    return [
        {"engine": s.engine, "status": s.status, "reason": s.error}
        for s in statuses
        if s.status in DEGRADED_ENGINE_STATUSES
    ]


_OPTIONAL_CONTEXT_PARTS = frozenset(
    {
        "chunks",
        "sources",
        "context_md",
        "messages",
        "system_prompt",
        "domain_intelligence",
        "compression",
        "skill",
    }
)
_DEFAULT_CONTEXT_INCLUDE = ("chunks", "sources")
_EMPTY_MARKS: dict[str, object] = {
    "source_url": None,
    "data_kind": None,
    "fetched_at": None,
    "published_at": None,
    "as_of": None,
    "age_s": None,
}


def _data_marks(r: ScoredResult) -> dict[str, object]:
    """Provenance and time marks of one result. Unknown stays None, never invented."""
    return {
        "source_url": r.source_url,
        "data_kind": r.data_kind,
        "fetched_at": None,
        "published_at": _iso(r.published_at),
        "as_of": _iso(r.as_of),
        # Same fallback as /v1/search: news items carry published_at, not as_of.
        "age_s": _age_s(r.as_of or r.published_at),
    }


def _apply_domain_filter(outcome: SearchOutcome, params: SearchParams) -> SearchOutcome:
    if not _has_domain_filter(params):
        return outcome
    include = [_norm_domain(d) for d in params.include_domains or [] if d.strip()]
    exclude = [_norm_domain(d) for d in params.exclude_domains or [] if d.strip()]
    kept = []
    for r in outcome.results:
        host = r.domain or (urlsplit(r.url).hostname or "")
        if include and not _domain_in(host, include):
            continue
        if exclude and _domain_in(host, exclude):
            continue
        kept.append(r)
    # Results existed but the filter removed them all: say so, never claim a true empty.
    complete = outcome.complete and (bool(kept) or not outcome.results)
    return dataclasses.replace(outcome, results=kept, complete=complete)


@dataclass(slots=True)
class SearchOutcome:
    query_id: uuid.UUID
    results: list[ScoredResult]
    statuses: list[EngineStatus]
    latency_ms: int
    cached: bool = False
    complete: bool = True
    age_s: int | None = None
    # docs/20 P2-4: interleaving variant served ("a"|"b", "" when disabled).
    interleave_variant: str = ""


def normalize_query(raw: str) -> str:
    """NFC normalize, trim, collapse inner whitespace."""
    normalized = unicodedata.normalize("NFC", raw)
    return " ".join(normalized.split())


class SearchPipeline:
    """Cache check -> fan-out -> merge -> score -> diversity cap (stages 3-7)."""

    def __init__(
        self,
        settings: Settings,
        registry,
        cache: CacheClient | None = None,
        health_registry: Any | None = None,
        health_writer: Any | None = None,
        gateway: Any | None = None,  # v2.5 P0-3: query expansion (optional)
    ) -> None:
        self.settings = settings
        self.registry = registry
        self.cache = cache
        self.gateway = gateway
        from app.retrieval.health import EngineBreakerRegistry

        self.health_registry = health_registry or EngineBreakerRegistry(
            threshold=settings.engine_auto_disable_threshold
        )
        self.health_writer = health_writer
        self._single_flight = SingleFlight()

    async def run(self, params: SearchParams, on_event: OnEvent = None) -> SearchOutcome:
        with _stage("search"):
            return await self._run_filtered(params, on_event)

    async def _personalize(self, params: SearchParams) -> SearchParams:
        """v2.5: attach per-key boosts + multi-query expansion sigs to params.

        Both are folded into the cache key, so a boosted or expanded search
        never reuses another caller's cached results. Any failure degrades
        to the plain query — personalization never fails a search.
        """
        owner = current_api_key_id.get() or "anonymous"
        # docs/20 P1-2: adaptive router — heuristic complexity classification
        # upgrades multi-hop/comparative/long queries to deep fan-out even
        # when the caller did not set deep=true. `deep` is part of the cache
        # key, so routed and explicit-deep searches share one entry safely.
        if (
            not params.deep
            and not params.skip_router  # Pass 1 P1: research sub-queries stay shallow
            and self.settings.adaptive_router_enabled
            and classify_complexity(
                normalize_query(params.query),
                min_words_deep=self.settings.adaptive_router_min_words_deep,
            )
            == "deep"
        ):
            params = dataclasses.replace(params, deep=True)
        if params.freshness_days is None and not params.skip_router:
            inferred_days = extract_implicit_freshness_days(params.query)
            if inferred_days is not None:
                params = dataclasses.replace(params, freshness_days=inferred_days)
        boosts = await load_boosts(owner, max_per_key=self.settings.boosts_max_per_key)
        # docs/20 P1-5: per-key memory — 👍/👎 feedback becomes domain boosts,
        # and the query itself is remembered (fire-and-forget, fail-open).
        mem_boosts = await load_memory_boosts(owner, settings=self.settings)
        boosts = [*boosts, *mem_boosts]
        # docs/20 P1-6: Space scope — pinned URLs become url-boosts (folded
        # into boosts_sig), and a restrict-space's domains become the
        # post-cache include-domain filter when the caller gave none.
        if params.space:
            if not self.settings.spaces_enabled:
                raise MetaSearchError(
                    ErrorCode.INVALID_REQUEST, "spaces are disabled", status_code=400
                )
            from app.retrieval.spaces import get_space, load_space_boosts, space_domain_scope

            space = await get_space(owner, params.space)
            if space is None:
                raise MetaSearchError(
                    ErrorCode.NOT_FOUND,
                    f"space not found: {params.space}",
                    status_code=404,
                )
            boosts = [
                *boosts,
                *await load_space_boosts(owner, params.space, settings=self.settings),
            ]
            domains = space_domain_scope(space)
            if space.restrict and domains and not params.include_domains:
                params = dataclasses.replace(params, include_domains=domains)
        params = dataclasses.replace(
            params, boosts_sig=rules_signature(boosts), boost_rules=tuple(boosts)
        )
        if self.settings.memory_enabled and params.record_memory:
            record_query_fire_and_forget(
                owner,
                normalize_query(params.query),
                max_per_key=self.settings.memory_max_per_key,
            )
        # docs/20 P2-4: deterministic interleave variant per (query, owner).
        if self.settings.interleave_enabled:
            from app.retrieval.interleave import assign_variant, variant_signature

            variant = assign_variant(
                normalize_query(params.query),
                owner,
                ratio=self.settings.interleave_ratio,
                salt=self.settings.interleave_salt,
            )
            params = dataclasses.replace(
                params, interleave_variant=variant, interleave_sig=variant_signature(variant)
            )
        if (
            self.gateway is not None
            and self.settings.query_expansion_enabled
            and params.expansion  # Pass 1 P1: research sub-queries skip LLM expansion
            # docs/36 A0b: a one-slot provider spends its slot on the answer, not on variants.
            and not _llm_scarce(self.gateway)
        ):
            # Pass 1 P2: memoize (query, lang, deep) -> variants for 10
            # minutes — a cached-hit re-run of the same long query must not
            # pay another LLM round-trip to re-derive the same expansion sig.
            memo_key = f"{normalize_query(params.query)}|{params.lang or ''}|{params.deep}"
            memo = _EXPANSION_MEMO.get(memo_key)
            if memo is not None and memo[0] > time.time():
                variants = memo[1]
            else:
                # Pass 2 P2#5: enforce the soft cap — evict the earliest-
                # expiring entries (query diversity within the TTL previously
                # grew the map unboundedly).
                while len(_EXPANSION_MEMO) >= 256:
                    oldest_key = min(_EXPANSION_MEMO, key=lambda mk: _EXPANSION_MEMO[mk][0])
                    _EXPANSION_MEMO.pop(oldest_key, None)
                variants = await expand_query(
                    self.gateway,
                    normalize_query(params.query),
                    lang=params.lang,
                    settings=self.settings,
                    force=params.deep,
                )
                _EXPANSION_MEMO[memo_key] = (time.time() + 600, variants)
                if len(_EXPANSION_MEMO) > 256:
                    # drop expired entries (amortized; small map by design)
                    now_t = time.time()
                    for k in [k for k, v in _EXPANSION_MEMO.items() if v[0] <= now_t]:
                        _EXPANSION_MEMO.pop(k, None)
            if variants:
                params = dataclasses.replace(
                    params,
                    expansion_sig=expansion_signature(normalize_query(params.query), variants),
                    expansion_variants=tuple(variants),
                )
        return params

    async def _run_filtered(self, params: SearchParams, on_event: OnEvent = None) -> SearchOutcome:
        params = await self._personalize(params)
        if on_event is None:
            normalized = normalize_query(params.query)
            cache_key = search_cache_key(normalized, params, news=params.news)
            outcome = await self._single_flight.run(
                cache_key, lambda: self._run_search(params, on_event=None)
            )
        else:
            outcome = await self._run_search(params, on_event=on_event)
        filtered = _apply_domain_filter(outcome, params)
        # Domain pushdown fallback: if include_domains wiped out cached/unscoped hits,
        # retry once with explicit `site:` clauses so domain-scoped queries still recall.
        budget_ctx = get_current_budget()
        if (
            params.include_domains
            and not filtered.results
            and outcome.results
            and not params.skip_router
            and (budget_ctx is None or budget_ctx.remaining() >= 0.8)
        ):
            site_clause = " OR ".join(
                f"site:{_norm_domain(d)}" for d in params.include_domains[:3] if d.strip()
            )
            if site_clause:
                pushed_params = dataclasses.replace(
                    params,
                    query=f"{normalize_query(params.query)} ({site_clause})",
                    skip_router=True,
                    expansion=False,
                    expansion_variants=(),
                    expansion_sig="",
                    record_memory=False,
                )
                pushed = await self._run_search(pushed_params, on_event=on_event)
                pushed_filtered = _apply_domain_filter(pushed, pushed_params)
                if pushed_filtered.results:
                    return pushed_filtered
        return filtered

    async def _run_search(self, params: SearchParams, on_event: OnEvent = None) -> SearchOutcome:
        started = time.perf_counter()
        query_id = uuid.uuid4()
        query = normalize_query(params.query)

        cached_payload = await self._cache_lookup(query, params)
        if cached_payload is not None:
            CACHE_EVENTS.labels(kind="search", outcome="hit").inc()
            cached_at = cached_payload.get("cached_at")
            age_s = max(0, int(time.time() - cached_at)) if cached_at is not None else 0
            return SearchOutcome(
                query_id=uuid.UUID(cached_payload["query_id"]),
                results=deserialize_results(cached_payload["results"]),
                statuses=[
                    EngineStatus(
                        engine=s["engine"], status=s["status"], results=s.get("results", 0)
                    )
                    for s in cached_payload["statuses"]
                ],
                latency_ms=int((time.perf_counter() - started) * 1000),
                cached=True,
                complete=bool(cached_payload.get("complete", True)),
                interleave_variant=params.interleave_variant,
                age_s=age_s,
            )
        CACHE_EVENTS.labels(kind="search", outcome="miss").inc()

        raws, statuses = await self._fanout(query, params, on_event)
        # v2.5 P0-3 + docs/29 B#8: multi-query — fan out variants concurrently
        # against GENERAL engines only (bounded by shared wall budget).
        if params.expansion_variants:

            async def _variant_fanout(variant: str) -> list[Any]:
                vraws, _vstatuses = await self._fanout(
                    variant,
                    dataclasses.replace(
                        params,
                        categories=["general"],
                        deep=False,
                        engines=None,
                        expansion_variants=(),
                    ),
                    None,
                    general_only=True,
                )
                return vraws

            variant_batches = await asyncio.gather(
                *(_variant_fanout(v) for v in params.expansion_variants),
                return_exceptions=True,
            )
            for batch in variant_batches:
                if isinstance(batch, BaseException):
                    logger.warning("expansion_variant_failed", error=type(batch).__name__)
                    continue
                raws.extend(batch)
        configs = await self.registry.configs()
        # docs/20 P2-4: treatment variant runs with the configured RRF weight.
        rrf_weight = (
            self.settings.interleave_treatment_rrf_weight
            if params.interleave_variant == "b"
            else self.settings.rrf_weight
        )
        results = merge(
            raws,
            query=query,
            registry=configs,
            news=params.news,
            rrf_weight=rrf_weight,
            boosts=list(params.boost_rules) or None,
            # docs/20 P1-8: configurable freshness half-lives (stale downrank).
            news_half_life_days=self.settings.freshness_half_life_days_news,
            other_half_life_days=self.settings.freshness_half_life_days_other,
        )
        if self.settings.safe_search_enabled:
            # docs/36 W2: keyless engines have no safe search of their own.
            kept_safe = [r for r in results if not is_adult(r.url, r.title, domain=r.domain)]
            if len(kept_safe) != len(results):
                logger.info("safe_search_dropped", dropped=len(results) - len(kept_safe))
                SAFE_SEARCH_DROPPED.inc(len(results) - len(kept_safe))
            results = kept_safe
        results = diversity_cap(results, max_per_domain=2, limit=params.k)

        latency_ms = int((time.perf_counter() - started) * 1000)
        if results and self.cache is not None:
            await self._cache_store(query, params, query_id, results, statuses)
        persist.persist_search(
            query_id=query_id,
            raw_text=params.query,
            normalized_text=query,
            lang=params.lang,
            params={
                "k": params.k,
                "categories": params.categories,
                "freshness_days": params.freshness_days,
                "engines": params.engines,
            },
            results=results,
        )
        is_complete = not _has_incomplete_status(statuses)
        return SearchOutcome(
            query_id=query_id,
            results=results,
            statuses=statuses,
            latency_ms=latency_ms,
            complete=is_complete,
            interleave_variant=params.interleave_variant,
        )

    async def _cache_lookup(self, query: str, params: SearchParams) -> dict | None:
        if self.cache is None:
            return None
        payload = await self.cache.get_json(search_cache_key(query, params, news=params.news))
        if not payload or not payload.get("results"):
            return None
        return payload

    async def _cache_store(
        self,
        query: str,
        params: SearchParams,
        query_id: uuid.UUID,
        results: list[ScoredResult],
        statuses: list[EngineStatus],
    ) -> None:
        if self.cache is None:
            return
        ttl_s = search_ttl_s(self.settings, news=params.news)
        if _has_incomplete_status(statuses):
            ttl_s = min(ttl_s, self.settings.cache_partial_ttl_s)
        categories = set(params.categories or [])
        if categories == {"general"} or params.news:
            categories |= infer_categories_from_query(query, news=params.news)
        if "financial" in categories:
            ttl_s = min(ttl_s, 300)
        is_complete = not _has_incomplete_status(statuses)
        await self.cache.set_json(
            search_cache_key(query, params, news=params.news),
            {
                "query_id": str(query_id),
                "cached_at": time.time(),
                "complete": is_complete,
                "results": serialize_results(results),
                "statuses": [
                    {"engine": s.engine, "status": s.status, "results": s.results} for s in statuses
                ],
            },
            ttl_s=ttl_s,
        )

    def _lite_fallback_ids(
        self,
        query: str,
        params: SearchParams,
        all_enabled: list[tuple[EngineConfig, SearchAdapter]],
        general_only: bool,
    ) -> set[str]:
        """Engines that join every Lite query (no SearXNG, no paid web API).

        docs/36 W2: news feeds used to join EVERY Lite query (added when DDG was
        the only web index) and buried technical answers under market headlines.
        With bing_web + mwmbl, the encyclopedia rides along always; for a
        Vietnamese query, query-aware news search too — Vietnamese web content in
        the keyless set comes mostly from VN publishers (golden VI hit@5 0.28 ->
        0.12 without it, 26/11 eval). Applies to deep and standard fan-out alike.
        """
        if self.settings.searxng_enabled or general_only:
            return set()
        if any(cfg.id in ("tavily", "serper", "brave") for cfg, _ in all_enabled):
            return set()
        ids = {"wikipedia"}
        if _looks_vietnamese(query, params.lang):
            ids |= {"bing_news", "google_news"}
        return ids

    async def _fanout(
        self, query: str, params: SearchParams, on_event: OnEvent, *, general_only: bool = False
    ) -> tuple[list[RawResult], list[EngineStatus]]:
        all_enabled = await self.registry.enabled()
        # Engines that joined only as the Lite fallback (not by intent): their
        # contribution is capped so a fallback cannot take over the page.
        fallback_only: set[str] = set()
        # docs/36 S5: quarantined engines go through the same selection so the
        # response can say which engine this query WOULD have used is held out.
        quarantine_probe = getattr(self.registry, "quarantined", None)
        held_out = await quarantine_probe() if callable(quarantine_probe) else []
        held_out_ids = {cfg.id for cfg, _ in held_out}
        enabled_ids = {c.id for c, _ in all_enabled}
        candidates = list(all_enabled) + [
            pair for pair in held_out if pair[0].id not in enabled_ids
        ]
        categories = set(params.categories or [])
        inferred_cats = infer_categories_from_query(query, news=params.news)
        fengshui_wanted = ("fengshui" in categories) or ("fengshui" in inferred_cats)
        biomed_wanted = (
            ("academic" in categories)
            or ("academic" in inferred_cats)
            or bool(_BIOMED_QUERY_RE.search(query))
        )
        if general_only:
            # v2.5 P0-3: expansion variants only hit general engines.
            candidates = [(cfg, ad) for cfg, ad in candidates if cfg.category == "general"]
        if params.engines:
            # Explicit engine list wins over category defaults.
            wanted = set(params.engines)
            candidates = [(cfg, ad) for cfg, ad in candidates if cfg.id in wanted]
        elif params.deep:
            # Deep mode (docs/19 W4) used to fan out to EVERY enabled engine; the
            # 26/11 probe found 8 verticals answering ok-0 (stooq, viet_stock,
            # stocktwits, stackexchange...) on unrelated queries while the query
            # hit the 3.6 s budget. docs/36 S6: deep = broad WITHIN the intent —
            # the broad families always, a vertical family only when requested,
            # inferred from the query, or preferred by the matched skill.
            deep_families = _DEEP_BROAD_CATEGORIES | categories | inferred_cats
            if params.freshness_days:
                deep_families = deep_families | {"news"}
            deep_skill: set[str] = set()
            if self.settings.skill_orchestration_enabled:
                hit = select_skill(
                    query,
                    requested_domain="auto",
                    deep=True,
                    min_words_deep=self.settings.adaptive_router_min_words_deep,
                )
                if hit.domain_id != "general_discovery":
                    deep_skill = set(hit.preferred_engines)
            deep_fallback = self._lite_fallback_ids(query, params, all_enabled, general_only)
            deep_skill |= _intent_extras(deep_families)
            fallback_only = {
                cfg.id
                for cfg, _ in candidates
                if cfg.id in deep_fallback
                and cfg.category not in deep_families
                and cfg.id not in deep_skill
            }
            candidates = [
                (cfg, ad)
                for cfg, ad in candidates
                if (cfg.id != "fengshui" or fengshui_wanted)
                and (cfg.id not in ("pubmed", "europepmc") or biomed_wanted)
                and (
                    cfg.category in deep_families or cfg.id in deep_skill or cfg.id in deep_fallback
                )
            ]
        else:
            # Vertical engines join when requested, inferred, or skill-preferred.
            if categories == {"general"} or params.news:
                categories |= inferred_cats
            skill_engines: set[str] = set()
            if self.settings.skill_orchestration_enabled and not general_only:
                skill_hit = select_skill(
                    query,
                    requested_domain="auto",
                    deep=params.deep,
                    min_words_deep=self.settings.adaptive_router_min_words_deep,
                )
                if skill_hit.domain_id != "general_discovery":
                    skill_engines = {
                        eid
                        for eid in skill_hit.preferred_engines
                        if eid != "fengshui" or fengshui_wanted
                    }
            lite_fallback_ids = self._lite_fallback_ids(query, params, all_enabled, general_only)
            if not general_only:
                skill_engines |= _intent_extras(categories)
            fallback_only = {
                cfg.id
                for cfg, _ in candidates
                if cfg.id in lite_fallback_ids
                and cfg.category != "general"
                and cfg.category not in categories
                and cfg.id not in skill_engines
            }
            candidates = [
                (cfg, ad)
                for cfg, ad in candidates
                if (cfg.id != "fengshui" or fengshui_wanted)
                and (
                    cfg.category == "general"
                    or cfg.category in categories
                    or cfg.id in skill_engines
                    or cfg.id in lite_fallback_ids
                )
            ]

        quarantined_statuses = [
            EngineStatus(
                engine=cfg.id, status="quarantined", results=0, ms=0, error=cfg.disabled_reason
            )
            for cfg, _ in candidates
            if cfg.id in held_out_ids
        ]
        candidates = [(cfg, ad) for cfg, ad in candidates if cfg.id not in held_out_ids]
        if not candidates:
            raise MetaSearchError(
                ErrorCode.NO_RESULTS,
                "No search engine is enabled for this request",
                details={
                    "requested_engines": params.engines or [],
                    "quarantined": [st.engine for st in quarantined_statuses],
                },
            )

        candidate_map = {cfg.id: (cfg, ad) for cfg, ad in candidates}
        candidate_ids = [cfg.id for cfg, _ in candidates]
        allowed_ids, skipped_ids = self.health_registry.filter_candidates(candidate_ids)

        raws: list[RawResult] = []
        statuses: list[EngineStatus] = list(quarantined_statuses)

        for sid in skipped_ids:
            statuses.append(EngineStatus(engine=sid, status="skipped_breaker", results=0, ms=0))

        active_candidates = [candidate_map[eid] for eid in allowed_ids]

        async def call_engine(cfg: EngineConfig, adapter: SearchAdapter) -> list[RawResult]:
            started = time.perf_counter()
            try:
                # Audit v2.4 round 9: an engine whose own timeout exceeds the
                # fan-out budget would ALWAYS be cancelled by the wait loop and
                # record a TIMEOUT penalty for a response that could never be
                # used. Clamp the per-engine timeout under the stage budget.
                engine_timeout = min(cfg.timeout_ms / 1000, max(0.5, hard_timeout - 0.05))
                results = await adapter.search(
                    query,
                    lang=params.lang,
                    categories=params.categories,
                    freshness_days=params.freshness_days,
                    max_results=(
                        min(cfg.max_results, _FALLBACK_MAX_RESULTS)
                        if cfg.id in fallback_only
                        else cfg.max_results
                    ),
                    timeout_s=engine_timeout,
                )
            except Exception as exc:
                ms = int((time.perf_counter() - started) * 1000)
                statuses.append(
                    EngineStatus(engine=cfg.id, status="error", ms=ms, error=str(exc)[:200])
                )
                ENGINE_CALLS.labels(engine=cfg.id, outcome="error").inc()
                logger.info("engine_failed", engine=cfg.id, error=str(exc)[:200])
                from app.retrieval.adapters.base import AdapterError
                from app.retrieval.health import Outcome

                outcome = Outcome.UPSTREAM_ERROR
                retry_after_s = None
                if isinstance(exc, AdapterError):
                    outcome = exc.kind
                    retry_after_s = exc.retry_after_s
                elif isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
                    outcome = Outcome.TIMEOUT

                self.health_registry.record(cfg.id, outcome, retry_after_s=retry_after_s)
                await self.registry.store.record_result(
                    cfg.id, ok=False, latency_ms=ms, outcome=str(outcome.value)
                )
                if self.health_writer:
                    self.health_writer.record(cfg.id, ok=False, latency_ms=ms)
                if on_event:
                    on_event(("engine_done", {"engine": cfg.id, "results": 0, "ms": ms}))
                return []
            ms = int((time.perf_counter() - started) * 1000)
            statuses.append(EngineStatus(engine=cfg.id, status="ok", results=len(results), ms=ms))
            ENGINE_CALLS.labels(engine=cfg.id, outcome="ok").inc()
            ENGINE_LATENCY.labels(engine=cfg.id).observe(ms / 1000)

            from app.retrieval.health import Outcome

            outcome = Outcome.EMPTY if len(results) == 0 else Outcome.OK
            self.health_registry.record(cfg.id, outcome)
            # docs/29 ISSUE-2: the sliding window needs the outcome kind
            # (SUCCESS/EMPTY/TIMEOUT/ERROR/...) not just the ok boolean.
            await self.registry.store.record_result(
                cfg.id, ok=True, latency_ms=ms, outcome=str(outcome.value)
            )
            if self.health_writer:
                self.health_writer.record(cfg.id, ok=True, latency_ms=ms)

            if on_event:
                on_event(("engine_done", {"engine": cfg.id, "results": len(results), "ms": ms}))
            return results

        from app.core.budget import get_current_budget

        budget = get_current_budget()
        hard_timeout = (
            budget.stage("search", self.settings.search_fanout_budget_s)
            if budget
            else self.settings.search_fanout_budget_s
        )
        soft_timeout = min(self.settings.search_soft_budget_s, hard_timeout)

        tasks = {
            asyncio.create_task(call_engine(cfg, adapter)): cfg.id
            for cfg, adapter in active_candidates
        }
        min_engines = self.settings.search_quorum_min_engines

        done: set[asyncio.Task[Any]] = set()
        pending = set(tasks.keys())
        successful_engines = 0
        start_mono = time.monotonic()

        quorum_met = False
        while pending:
            elapsed = time.monotonic() - start_mono
            remaining_hard = hard_timeout - elapsed
            if remaining_hard <= 0.0:
                break
            # docs/19 W4: deep mode disables the quorum early-return — the whole
            # point is to wait for ALL engines (still bounded by hard budget).
            if not params.deep and elapsed >= soft_timeout and successful_engines >= min_engines:
                quorum_met = True
                break

            step_timeout = min(
                remaining_hard,
                max(0.01, soft_timeout - elapsed) if successful_engines < min_engines else 0.05,
            )
            step_done, pending = await asyncio.wait(
                pending, timeout=step_timeout, return_when=asyncio.FIRST_COMPLETED
            )
            for t in step_done:
                done.add(t)
                with contextlib.suppress(Exception):
                    res = t.result()
                    if res and len(res) > 0:
                        successful_engines += 1

        if pending:
            from app.retrieval.health import Outcome

            outcome = Outcome.CANCELLED if quorum_met else Outcome.TIMEOUT
            status_str = "cancelled" if quorum_met else "timeout"

            for task in pending:
                engine_id = tasks[task]
                statuses.append(EngineStatus(engine=engine_id, status=status_str))
                ENGINE_CALLS.labels(engine=engine_id, outcome=status_str).inc()
                self.health_registry.record(engine_id, outcome)
                if self.health_writer and not quorum_met:
                    self.health_writer.record(engine_id, ok=False, latency_ms=0)
                task.cancel()
            # Let cancellations settle so no task leaks past the request.
            await asyncio.gather(*pending, return_exceptions=True)

        for task in done:
            exc = task.exception()
            if exc is None:
                raws.extend(task.result())
        return raws, statuses


def _score_chunks_sync(
    query: str, results: list[ScoredResult], pages: list[PageContent]
) -> list[tuple[float, Chunk]]:
    scored_chunks: list[tuple[float, Chunk]] = []
    res_by_url: dict[str, ScoredResult] = {}
    for r in results:
        res_by_url[r.url] = r
        res_by_url.setdefault(r.canonical_url, r)

    scraped_urls: set[str] = set()
    for page in pages:
        scraped_urls.add(page.url)
        scraped_urls.add(page.final_url)
        try:
            canon_page_url = canonicalize(page.url)
            scraped_urls.add(canon_page_url)
        except Exception:
            canon_page_url = None
        matched_res = res_by_url.get(page.url) or (
            res_by_url.get(canon_page_url) if canon_page_url else None
        )
        result_score = matched_res.score if matched_res else 0.0
        md_body = page.markdown
        # Preserve quantitative synthesis snippets from vertical adapters even when scraped
        if (
            matched_res is not None
            and matched_res.snippet
            and any(a in _QUANT_ADAPTERS for a in matched_res.adapters)
            and matched_res.snippet[:80] not in md_body
        ):
            md_body = f"{matched_res.snippet}\n\n{md_body}"
        page_chunks = chunk_markdown(md_body, document_url=page.url, source_title=page.title)
        # docs/30 BP-3: stamp source freshness onto each chunk for the prompt.
        pub = matched_res.published_at if matched_res else None
        date_hint = ""
        if pub is not None:
            age_days = max(0, (datetime.now(UTC) - pub).days)
            date_hint = f"published {pub.strftime('%Y-%m-%d')} · {age_days}d ago"
        for chunk in page_chunks:
            chunk.date_hint = date_hint
            score = heuristic_chunk_score(
                query,
                chunk.content,
                result_score,
                chunk.position,
                heading_path=chunk.heading_path,
            )
            scored_chunks.append((score, chunk))

    # Fallback: for any search result whose URL could not be scraped (or was blocked),
    # ground the synthesizer using its search snippet so quantitative data is never lost.
    for r in results:
        if r.url in scraped_urls or r.canonical_url in scraped_urls:
            continue
        snippet_text = (r.snippet or "").strip()
        if not snippet_text:
            continue
        fallback_md = f"# {r.title}\n\n{snippet_text}" if r.title else snippet_text
        fallback_chunks = chunk_markdown(
            fallback_md, document_url=r.url, source_title=r.title or r.url
        )
        pub = r.published_at
        date_hint = ""
        if pub is not None:
            age_days = max(0, (datetime.now(UTC) - pub).days)
            date_hint = f"published {pub.strftime('%Y-%m-%d')} · {age_days}d ago"
        for chunk in fallback_chunks:
            chunk.date_hint = date_hint
            score = heuristic_chunk_score(
                query,
                chunk.content,
                r.score,
                chunk.position,
                heading_path=chunk.heading_path,
            )
            scored_chunks.append((score, chunk))

    scored_chunks.sort(key=lambda pair: -pair[0])
    return scored_chunks


_FLIGHT_DONE = object()
# A caller that joined a running answer gives up when that answer goes quiet this long.
# The first caller keeps the old behaviour: the LLM gateway's own timeouts bound it.
_FLIGHT_IDLE_TIMEOUT_S = 60.0


class _BoundedMemo:
    """Tiny process-local LRU for thread-rewrite results.

    Keyed by (prior_answer_id, raw follow-up) so resending the same threaded
    turn reuses the SAME rewritten query — deterministic for the an:v4 cache
    key and free of an extra LLM call (audit R2: the un-memoized rewrite both
    under-counted tokens and made every resend a cache miss).
    """

    __slots__ = ("_data", "_max")

    def __init__(self, max_entries: int = 256) -> None:
        self._data: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._max = max_entries

    def get(self, key: tuple[str, str]) -> str | None:
        value = self._data.pop(key, None)
        if value is not None:
            self._data[key] = value  # re-insert as most-recently used
        return value

    def put(self, key: tuple[str, str], value: str) -> None:
        self._data[key] = value
        while len(self._data) > self._max:
            self._data.popitem(last=False)

    def clear(self) -> None:
        self._data.clear()


_REWRITE_MEMO = _BoundedMemo()


class _AnswerFlight:
    """One running answer shared by identical concurrent requests.

    Every subscriber first gets the events produced so far, then the live ones, so the
    first caller and the callers that join later all stream tokens as they come.
    """

    def __init__(self) -> None:
        self.task: asyncio.Task[None] | None = None
        self.events: list[Event] = []
        self.subscribers: list[asyncio.Queue[object]] = []
        self.listeners: list[Callable[[Event], None]] = []

    def subscribe(self, on_event: OnEvent) -> asyncio.Queue[object]:
        queue: asyncio.Queue[object] = asyncio.Queue()
        for event in self.events:
            queue.put_nowait(event)
        self.subscribers.append(queue)
        if on_event is not None:
            self.listeners.append(on_event)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[object], on_event: OnEvent) -> None:
        with contextlib.suppress(ValueError):
            self.subscribers.remove(queue)
        if on_event is not None:
            with contextlib.suppress(ValueError):
                self.listeners.remove(on_event)

    def publish(self, item: object) -> None:
        for queue in self.subscribers:
            queue.put_nowait(item)

    def fan_out(self, event: Event) -> None:
        for listener in list(self.listeners):
            try:
                listener(event)
            except Exception as exc:  # one caller's callback must not break the others
                logger.warning("answer_flight_listener_failed", error=type(exc).__name__)


def _build_answer_flight_key(
    params: SearchParams,
    *,
    model: str | None = None,
    llm_override: LLMOverride | None = None,
    council_mode: bool = False,
    council_endpoints: list[LLMOverride] | None = None,
    domain: str = "auto",
) -> str:
    key_dict = {
        "query": normalize_query(params.query),
        "lang": params.lang,
        "k": params.k,
        "categories": sorted(params.categories or []),
        "engines": sorted(params.engines or []) if params.engines else None,
        "freshness_days": params.freshness_days,
        "include_snippets": params.include_snippets,
        "news": params.news,
        "timeout_ms": params.timeout_ms,
        "include_domains": sorted(params.include_domains or []),
        "exclude_domains": sorted(params.exclude_domains or []),
        "model": model,
        "domain": domain or "auto",
        # Audit Pass 1 P1: per-key personalization + space scope were absent —
        # two concurrent callers (different keys/spaces/boosts) shared one
        # flight and each received the other's personalized answer.
        "space": getattr(params, "space", None),
        "boosts_sig": getattr(params, "boosts_sig", ""),
        "expansion_sig": getattr(params, "expansion_sig", ""),
        "owner": current_api_key_id.get() or "anonymous",
        "council_mode": council_mode,
        "council_endpoints": [
            ep.model_dump() if hasattr(ep, "model_dump") else str(ep)
            for ep in (council_endpoints or [])
        ],
        "llm_override": (
            llm_override.model_dump() if hasattr(llm_override, "model_dump") else str(llm_override)
        )
        if llm_override
        else None,
    }
    raw = json.dumps(key_dict, sort_keys=True, default=str)
    return "an_flight:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


class AnswerPipeline:
    """Cache -> search -> scrape -> chunk -> rerank -> synthesize (stages 8-11)."""

    def __init__(
        self,
        settings: Settings,
        search: SearchPipeline,
        scraper: Scraper,
        gateway: LLMGateway,
        reranker: Reranker,
        cache: CacheClient | None = None,
        embedder: EmbeddingClient | None = None,
    ) -> None:
        self.settings = settings
        self.search = search
        self.scraper = scraper
        self.gateway = gateway
        self.reranker = reranker
        self.cache = cache
        self.embedder = embedder
        self._flights: dict[str, _AnswerFlight] = {}

    async def run(
        self,
        params: SearchParams,
        *,
        model: str | None = None,
        llm_override: LLMOverride | None = None,
        council_mode: bool = False,
        council_endpoints: list[LLMOverride] | None = None,
        domain: str = "auto",
        thread_context: dict[str, str] | None = None,
        on_event: OnEvent = None,
    ) -> AsyncIterator[Event]:
        gateway = (
            self.gateway.with_override(llm_override)
            if llm_override is not None and hasattr(self.gateway, "with_override")
            else self.gateway
        )
        # docs/30 A5: the answer surface users judge defaults to the report
        # model (not the quick model) — quality > speed for /v1/answer.
        default_model = getattr(gateway, "default_report_model", self.settings.llm_report_model)
        override_model = llm_override.model if llm_override and llm_override.model else None
        effective_model = override_model or model or default_model
        use_council = council_mode or bool(council_endpoints) or self.settings.llm_council_enabled

        # docs/30 BP-1: thread carry. Order matters (audit R2): cache-check the
        # RAW follow-up first so a cacheable query never pays the rewrite hop;
        # the rewrite (one cheap LLM call) runs only on a miss and is memoized
        # by (prior_answer_id, follow-up) so resending the same turn yields the
        # same an:v4 cache key instead of defeating the cache.
        cacheable = llm_override is None and not use_council
        if cacheable:
            replay = await self._cache_hit(params, effective_model, domain=domain)
            if replay is not None:
                async for event in replay:
                    yield event
                return

        if thread_context and thread_context.get("prior_question"):
            try:
                memo_key = (
                    thread_context.get("prior_answer_id") or "",
                    params.query,
                )
                rewritten = _REWRITE_MEMO.get(memo_key)
                if rewritten is None and _llm_scarce(gateway):
                    # docs/36 A0b: no LLM round-trip to spare — carry the prior
                    # question's words instead (deterministic, still standalone).
                    carried = f"{thread_context['prior_question']} {params.query}"
                    rewritten = " ".join(carried.split())[:200]
                if rewritten is None:
                    rewrite_prompt = (
                        f"Previous question: {thread_context['prior_question']}\n"
                        f"Previous answer (truncated): "
                        f"{thread_context.get('prior_answer_md', '')[:500]}\n"
                        f"Follow-up question: {params.query}\n"
                        "Rewrite the follow-up as a STANDALONE search query (keyword-style, "
                        "<=15 words, same language, include entities from context). "
                        "Output ONLY the rewritten query text, nothing else."
                    )
                    rewrite_text, usage = await with_purpose(
                        "rewrite",
                        gateway.complete(
                            [{"role": "user", "content": rewrite_prompt}],
                            max_tokens=60,
                            task="thread_rewrite",
                        ),
                    )
                    record_usage(effective_model, usage)
                    # Sanitize: the rewrite is unsanitized LLM text that becomes
                    # a retrieval query AND a cache key — collapse whitespace,
                    # drop control chars, hard-cap length.
                    rewritten = " ".join(rewrite_text.strip().strip('"').split())[:200]
                    if rewritten and len(rewritten) > 3:
                        _REWRITE_MEMO.put(memo_key, rewritten)
                    else:
                        rewritten = None
                if rewritten:
                    original_query = params.query
                    params = dataclasses.replace(params, query=rewritten)
                    # Yielded (not on_event) so every consumer — direct run()
                    # and the SSE bridge alike — observes the rewrite.
                    yield (
                        "thread_rewrite",
                        {"original": original_query, "rewritten": rewritten},
                    )
                    # The rewritten query is the one being searched: give it its
                    # own cache lookup (a memoized rewrite replays instantly).
                    if cacheable:
                        replay = await self._cache_hit(params, effective_model, domain=domain)
                        if replay is not None:
                            async for event in replay:
                                yield event
                            return
            except Exception as exc:
                logger.warning("thread_rewrite_failed", error=type(exc).__name__)

        flight_key = _build_answer_flight_key(
            params,
            model=effective_model,
            llm_override=llm_override,
            council_mode=council_mode,
            council_endpoints=council_endpoints,
            domain=domain,
        )

        # No await between lookup, subscribe and task creation: joining is atomic.
        flight = self._flights.get(flight_key)
        is_first = flight is None
        if flight is None:
            flight = _AnswerFlight()
            self._flights[flight_key] = flight
        queue = flight.subscribe(on_event)
        if is_first:
            flight.task = asyncio.create_task(
                self._produce_answer(
                    flight_key,
                    flight,
                    params,
                    model=effective_model,
                    llm_override=llm_override,
                    council_mode=council_mode,
                    council_endpoints=council_endpoints,
                    domain=domain,
                )
            )

        finished = False
        try:
            while True:
                if is_first:
                    item = await queue.get()
                else:
                    try:
                        item = await asyncio.wait_for(queue.get(), _FLIGHT_IDLE_TIMEOUT_S)
                    except TimeoutError:
                        raise MetaSearchError(
                            ErrorCode.DEADLINE_EXCEEDED,
                            "The shared answer stopped producing output",
                        ) from None
                if item is _FLIGHT_DONE:
                    finished = True
                    break
                if isinstance(item, BaseException):
                    finished = True
                    raise item
                yield item  # type: ignore[misc]
        finally:
            # Runs on normal end, error, cancellation and aclose() alike.
            flight.unsubscribe(queue, on_event)
            task = flight.task
            if not finished and not flight.subscribers and task is not None and not task.done():
                if self._flights.get(flight_key) is flight:
                    del self._flights[flight_key]
                task.cancel()

    async def _produce_answer(
        self,
        flight_key: str,
        flight: _AnswerFlight,
        params: SearchParams,
        *,
        model: str | None = None,
        llm_override: LLMOverride | None = None,
        council_mode: bool = False,
        council_endpoints: list[LLMOverride] | None = None,
        domain: str = "auto",
    ) -> None:
        end: object = _FLIGHT_DONE
        try:
            async for event in self._run_answer(
                params,
                model=model,
                llm_override=llm_override,
                council_mode=council_mode,
                council_endpoints=council_endpoints,
                domain=domain,
                on_event=flight.fan_out,
            ):
                flight.events.append(event)
                flight.publish(event)
        except Exception as exc:
            end = exc
        finally:
            # The flight leaves the table as soon as it ends, whoever is still reading, so a
            # later identical request starts fresh instead of replaying this one.
            if self._flights.get(flight_key) is flight:
                del self._flights[flight_key]
            flight.publish(end)

    async def _run_answer(
        self,
        params: SearchParams,
        *,
        model: str | None = None,
        llm_override: LLMOverride | None = None,
        council_mode: bool = False,
        council_endpoints: list[LLMOverride] | None = None,
        domain: str = "auto",
        on_event: OnEvent = None,
    ) -> AsyncIterator[Event]:
        started = time.perf_counter()
        use_council = council_mode or bool(council_endpoints) or self.settings.llm_council_enabled
        gateway = (
            self.gateway.with_override(llm_override)
            if llm_override is not None and hasattr(self.gateway, "with_override")
            else self.gateway
        )
        default_model = getattr(gateway, "default_quick_model", self.settings.llm_quick_model)
        override_model = llm_override.model if llm_override and llm_override.model else None
        model = override_model or model or default_model

        # run() already looked the answer cache up before starting this flight.
        yield ("status", {"stage": "searching", "detail": params.query})
        outcome = await self.search.run(params, on_event=on_event)
        if not outcome.results:
            raise _no_results(outcome.statuses)
        outcome = _on_topic(outcome, params.query)

        sources = [
            {"url": r.url, "title": r.title, "domain": r.domain, "score": round(r.score, 4)}
            for r in outcome.results
        ]
        yield ("sources", {"sources": sources})

        yield ("status", {"stage": "scraping", "detail": f"{len(outcome.results)} pages"})
        budget_ctx = get_current_budget()
        scrape_timeout = (
            budget_ctx.stage("scrape", 5.0) if budget_ctx else self.settings.scrape_timeout_s
        )
        with _stage("scrape"):
            try:
                async with asyncio.timeout(max(0.05, float(scrape_timeout)) + 0.15):
                    pages = await self.scraper.scrape_many(
                        [r.url for r in outcome.results], timeout_s=scrape_timeout
                    )
            except TimeoutError:
                pages = [
                    PageFailure(url=r.url, status="failed", error="scrape stage deadline exceeded")
                    for r in outcome.results
                ]
        ok_pages = [p for p in pages if isinstance(p, PageContent)]

        normalized_q = normalize_query(params.query)
        scored_chunks = await self._score_chunks(normalized_q, outcome.results, ok_pages)
        scored_chunks = await self._merge_space_chunks(normalized_q, params, scored_chunks)
        if not scored_chunks:
            raise MetaSearchError(
                ErrorCode.NO_RESULTS,
                "Search returned results but none could be scraped for synthesis",
                details={"engines_status": _status_map(outcome.statuses)},
            )

        chunks, rerank_info = await self._rerank_info(normalized_q, scored_chunks)
        counter = make_counter(self.settings)
        skill_sel = (
            select_skill(
                normalized_q,
                requested_domain=domain,
                deep=params.deep,
                min_words_deep=self.settings.adaptive_router_min_words_deep,
            )
            if self.settings.skill_orchestration_enabled
            else None
        )
        # docs/29 DEFER-B (audit B#22): regex/tokenize-heavy compression
        # runs off the event loop like _score_chunks/hybrid already do.
        comp_outcome = await run_cpu(
            compress_chunks,
            chunks,
            query=normalized_q,
            budget=self.settings.answer_context_budget,
            count=counter,
            enabled=self.settings.context_compression_enabled,
            min_chunks=self.settings.context_compression_min_chunks,
            profile=skill_sel.compression_profile if skill_sel else "balanced",
        )
        included = await run_cpu(
            build_context,
            comp_outcome.chunks,
            budget=self.settings.answer_context_budget,
            count=counter,
        )
        answer_id = uuid.uuid4()
        owner = current_api_key_id.get() or "anonymous"

        if use_council:
            from app.llm.council import DreamRSICouncilEngine

            yield (
                "status",
                {
                    "stage": "council_cross_review",
                    "detail": f"Dream-RSI Council & Cross-Review ({len(chunks)} chunks)",
                },
            )
            council_engine = DreamRSICouncilEngine(self.settings, gateway)
            try:
                verdict = await council_engine.run_council(
                    normalized_q,
                    included,
                    endpoints=council_endpoints,
                    domain=domain,
                )
            except LLMError as exc:
                logger.warning("llm_council_failed", error=str(exc)[:200])
                if skill_sel is not None:
                    get_task_observer().record(
                        skill_id=skill_sel.skill_id,
                        domain_id=skill_sel.domain_id,
                        complexity=skill_sel.complexity,
                        ok=False,
                        latency_ms=int((time.perf_counter() - started) * 1000),
                        compression_saved_pct=comp_outcome.stats.saved_pct,
                        error_code=getattr(exc, "code", "internal"),
                    )
                yield (
                    "error",
                    {"code": getattr(exc, "code", "internal"), "message": str(exc)[:200]},
                )
                return

            verdict_text = str(verdict.get("verdict_md") or "")
            _CHUNK = 48  # SSE token chunk size (chars)
            for i in range(0, len(verdict_text), _CHUNK):
                yield ("token", {"t": verdict_text[i : i + _CHUNK]})
            citations_payload = list(verdict.get("citations") or [])
            claims = (
                check_claims(
                    verdict_text, included, threshold=self.settings.claim_entailment_threshold
                )
                if self.settings.claim_check_enabled
                else ClaimCheck(unsupported_markers=[], flagged_sentences=[])
            )
            yield (
                "citations",
                {
                    "citations": citations_payload,
                    "invalid_markers": list(verdict.get("invalid_markers") or []),
                    "unsupported_markers": claims.unsupported_markers,
                },
            )
            follow_ups = await self._followups(gateway, normalized_q, verdict_text)
            if follow_ups:
                yield ("follow_ups", {"follow_ups": follow_ups})
            council_meta = {
                "domain": verdict.get("domain"),
                "domain_name": verdict.get("domain_name"),
                "chairman_model": verdict.get("chairman_model"),
                "consensus_agreement_score": verdict.get("consensus_agreement_score"),
                "panelists": verdict.get("panelists"),
                "cross_reviews": verdict.get("cross_reviews"),
                "dream_rsi_policy": verdict.get("dream_rsi_policy"),
            }
            yield ("council", council_meta)
            latency_ms = int((time.perf_counter() - started) * 1000)
            if skill_sel is not None:
                get_task_observer().record(
                    skill_id=skill_sel.skill_id,
                    domain_id=skill_sel.domain_id,
                    complexity=skill_sel.complexity,
                    ok=True,
                    latency_ms=latency_ms,
                    compression_saved_pct=comp_outcome.stats.saved_pct,
                    citations_count=len(citations_payload),
                    invalid_markers_count=len(verdict.get("invalid_markers") or []),
                    unsupported_markers_count=len(claims.unsupported_markers),
                )
            if (
                self.settings.memory_recall_enabled
                and self.settings.memory_enabled
                and outcome.complete
                and bool(ok_pages)
            ):
                record_observation_fire_and_forget(
                    owner,
                    query=normalized_q,
                    answer_md=verdict_text,
                    sources=sources,
                    domain_id=skill_sel.domain_id if skill_sel else domain,
                    skill_id=skill_sel.skill_id if skill_sel else "council",
                    max_per_key=self.settings.memory_max_per_key,
                )
            # F2 + B#26: council answers persist real aggregated panel/chairman usage.
            usage_d = verdict.get("usage") or {}
            council_usage = Usage(
                input_tokens=int(usage_d.get("input_tokens") or 0),
                output_tokens=int(usage_d.get("output_tokens") or 0),
            )
            finalize = asyncio.create_task(
                self._finalize_answer(
                    pages=ok_pages,
                    chunks=chunks,
                    answer_id=answer_id,
                    query_id=outcome.query_id,
                    content_md=verdict_text,
                    model=str(verdict.get("chairman_model") or model),
                    usage=council_usage,
                    latency_ms=latency_ms,
                    citations=[
                        (c.get("n", 0), c.get("url", ""), c.get("title", ""), None)
                        for c in citations_payload
                    ],
                    query=normalized_q,
                    status="complete",
                )
            )
            _background_tasks.add(finalize)
            finalize.add_done_callback(_log_background)
            done_council: dict[str, Any] = {
                "answer_id": str(answer_id),
                "latency_ms": latency_ms,
                "complete": outcome.complete and bool(ok_pages),
                "status": "complete",
                "model": str(verdict.get("chairman_model") or model),
                "cached": False,
                "council": council_meta,
                "follow_ups": follow_ups,
                "compression": comp_outcome.stats.to_dict(),
                "rerank": rerank_info,
                "grounding": grounding_summary(verdict_text, claims),
            }
            if skill_sel is not None:
                done_council["skill"] = skill_sel.to_dict()
            yield ("done", done_council)
            return

        yield ("status", {"stage": "synthesizing", "detail": f"{len(chunks)} chunks"})
        memory_context = (
            await recall_context_for_query(
                owner,
                normalized_q,
                max_tokens=self.settings.memory_recall_max_tokens,
            )
            if (self.settings.memory_recall_enabled and self.settings.memory_enabled)
            else ""
        )
        # docs/30 A4: domain rubric system prompt for financial/legal/health
        # queries — the domain_intelligence machinery was bypassed on the
        # answer surface where users judge quality.
        domain_sys = build_domain_system_prompt(SYSTEM_PROMPT, normalized_q, domain)

        def _messages_for(ctx: list[tuple[int, Chunk]]) -> list[dict[str, str]]:
            return build_messages(
                normalized_q,
                ctx,
                system_prompt=domain_sys,
                skill_prompt=skill_sel.prompt_instruction if skill_sel else "",
                memory_context=memory_context,
                language=answer_language(params.query, params.lang),
            )

        # docs/36 A0: never send a prompt the provider is known to reject (413).
        included, messages = _fit_prompt(included, _messages_for, _prompt_limit(gateway))

        text_parts: list[str] = []
        usage = Usage()
        finish_reasons: set[str] = set()
        try:
            # docs/30 BP-4: citation_map is sent BEFORE the stream loop so the
            # client can render clickable citation chips instantly. On an LLM
            # dispatch failure the map may dangle (an error event follows) —
            # harmless by contract: the map is provisional, the final validated
            # `citations` event supersedes it, and JSON mode ignores it.
            if included:
                yield (
                    "citation_map",
                    {
                        "map": [
                            {
                                "n": i + 1,
                                "url": chunk.document_url,
                                "title": chunk.source_title,
                                "chunk_id": chunk.id,
                            }
                            for i, (_score, chunk) in enumerate(included)
                        ]
                    },
                )

            def _refit_answer(limit: int) -> list[dict[str, str]] | None:
                # W7 MS-1/MS-2: the prompt is sized for the primary provider; a fallback
                # with a smaller cap (pollinations 16,000 when the LBS gateway is down)
                # gets the top-ranked prefix of the sources - [n] numbering unchanged.
                return _fit_prompt(included, _messages_for, limit)[1]

            # The gateway is injectable (deps); only the real one takes the refit hook.
            answer_kwargs: dict[str, Any] = (
                {"fit_to": _refit_answer} if isinstance(gateway, LLMGateway) else {}
            )
            for shrink_attempt in range(2):
                try:
                    async for delta in purposed(
                        "answer", gateway.stream(messages, model=model, **answer_kwargs)
                    ):
                        if delta.text:
                            text_parts.append(delta.text)
                            yield ("token", {"t": delta.text})
                        if delta.finish_reason:
                            finish_reasons.add(delta.finish_reason)
                        if delta.usage:
                            usage.input_tokens += delta.usage.input_tokens
                            usage.output_tokens += delta.usage.output_tokens
                    break
                except LLMStatusError as exc:
                    # docs/36 A0: one retry with half the context after a 413 —
                    # the gateway has learned the cap; numbering stays a prefix,
                    # so the provisional citation_map remains valid.
                    if (
                        not exc.payload_too_large
                        or text_parts
                        or shrink_attempt
                        or len(included) < 2
                    ):
                        raise
                    half = max(1, len(included) // 2)
                    included, messages = _fit_prompt(
                        included[:half], _messages_for, _prompt_limit(gateway)
                    )
                    logger.info("answer_context_shrunk", kept=len(included))
        except LLMError as exc:
            logger.warning("llm_stream_failed", error=str(exc)[:200])
            if skill_sel is not None:
                get_task_observer().record(
                    skill_id=skill_sel.skill_id,
                    domain_id=skill_sel.domain_id,
                    complexity=skill_sel.complexity,
                    ok=False,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    compression_saved_pct=comp_outcome.stats.saved_pct,
                    error_code=getattr(exc, "code", "internal"),
                )
            error: dict[str, object] = {
                "code": getattr(exc, "code", "internal"),
                "message": str(exc)[:200],
            }
            retry_after_val = getattr(exc, "retry_after_s", None)
            if retry_after_val is not None:
                error["retry_after_s"] = round(float(retry_after_val), 1)
            yield ("error", error)
            return
        record_usage(model, usage)
        # DAT-07: a "length" cut-off is not a complete answer.
        answer_status = "truncated" if "length" in finish_reasons else "complete"

        check = validate_citations("".join(text_parts), included)
        latency_ms = int((time.perf_counter() - started) * 1000)
        citations_payload = [
            {"n": c.n, "url": c.url, "title": c.title, "chunk_id": c.chunk_id}
            for c in check.citations
        ]
        # v2.5 P0-4: claim-level support check — reported, never stripped silently.
        # docs/30 perf: O(sentences * cited chunks * tokens) of regex tokenization
        # runs off the event loop via run_cpu (the biggest post-stream stall).
        claims = (
            await run_cpu(
                check_claims,
                check.text,
                included,
                threshold=self.settings.claim_entailment_threshold,
            )
            if self.settings.claim_check_enabled
            else ClaimCheck(unsupported_markers=[], flagged_sentences=[])
        )

        yield (
            "citations",
            {
                "citations": citations_payload,
                "invalid_markers": check.invalid_markers,
                "unsupported_markers": claims.unsupported_markers,
            },
        )

        # v2.5 P0-5: follow-up suggestions (cheap call, failures -> no event).
        follow_ups = await self._followups(gateway, normalized_q, check.text)
        if follow_ups:
            yield ("follow_ups", {"follow_ups": follow_ups})

        if skill_sel is not None:
            get_task_observer().record(
                skill_id=skill_sel.skill_id,
                domain_id=skill_sel.domain_id,
                complexity=skill_sel.complexity,
                ok=True,
                latency_ms=latency_ms,
                compression_saved_pct=comp_outcome.stats.saved_pct,
                citations_count=len(citations_payload),
                invalid_markers_count=len(check.invalid_markers),
                unsupported_markers_count=len(claims.unsupported_markers),
            )

        # REL-04: Cache write and DB finalize MUST be executed/scheduled before done event
        # so if the client disconnects immediately on done, cache and storage are never lost!
        is_complete = outcome.complete and bool(ok_pages) and answer_status == "complete"
        if self.settings.memory_recall_enabled and self.settings.memory_enabled and is_complete:
            record_observation_fire_and_forget(
                owner,
                query=normalized_q,
                answer_md=check.text,
                sources=sources,
                domain_id=skill_sel.domain_id if skill_sel else domain,
                skill_id=skill_sel.skill_id if skill_sel else "",
                max_per_key=self.settings.memory_max_per_key,
            )
        if (
            self.cache is not None
            and llm_override is None
            and not use_council
            and answer_status == "complete"
            and is_complete
        ):
            try:
                await self._cache_store(
                    params,
                    model,
                    answer_id,
                    check.text,
                    citations_payload,
                    sources,
                    follow_ups=follow_ups,
                    domain=domain,
                )
            except Exception as exc:
                logger.warning("answer_cache_store_failed", error=type(exc).__name__)

        finalize = asyncio.create_task(
            self._finalize_answer(
                pages=ok_pages,
                chunks=chunks,
                answer_id=answer_id,
                query_id=outcome.query_id,
                content_md=check.text,
                model=model,
                usage=usage,
                latency_ms=latency_ms,
                citations=[(c.n, c.url, c.title, c.chunk_id) for c in check.citations],
                query=normalized_q,
                status=answer_status,
                cacheable=not _has_domain_filter(params),
                semantic_cacheable=_semantic_cacheable(params),
            )
        )
        _background_tasks.add(finalize)
        finalize.add_done_callback(_log_background)

        done_payload: dict[str, Any] = {
            "answer_id": str(answer_id),
            "answer_md": check.text,
            "latency_ms": latency_ms,
            "complete": outcome.complete and bool(ok_pages) and answer_status == "complete",
            "status": answer_status,
            "model": model,
            "cached": False,
            "follow_ups": follow_ups,
            "compression": comp_outcome.stats.to_dict(),
            "rerank": rerank_info,
            "grounding": grounding_summary(check.text, claims),
        }
        if skill_sel is not None:
            done_payload["skill"] = skill_sel.to_dict()
        yield ("done", done_payload)

    async def _followups(self, gateway: LLMGateway, query: str, answer_text: str) -> list[str]:
        """v2.5 P0-5: suggest up to followups_max follow-up questions (Perplexity-style).

        One cheap completion; any failure or missing LLM -> [] — follow-ups are
        a convenience and must never fail or slow the answer path meaningfully.
        """
        if not self.settings.followups_enabled or getattr(gateway, "provider", "none") == "none":
            return []
        if _llm_scarce(gateway):
            return []  # docs/36 A0b: the one slot already served the answer
        # Perf guard: never spend the tail of a tight request budget on follow-ups.
        _b = get_current_budget()
        if _b is not None and _b.remaining() < 0.25 * _b.total_timeout_s:
            return []
        tail = answer_text[-1500:]
        try:
            text, _usage = await with_purpose(
                "answer",
                gateway.complete(
                    [
                        {
                            "role": "system",
                            "content": (
                                "Given a search query and its answer, suggest up to "
                                f"{self.settings.followups_max} follow-up questions the user would "
                                "naturally ask next. Same language as the query. One per line, "
                                "no numbering, no quotes, no commentary."
                            ),
                        },
                        {"role": "user", "content": f"Query: {query}\n\nAnswer:\n{tail}"},
                    ],
                    max_tokens=200,
                    task="followups",
                ),
            )
        except Exception as exc:
            logger.info("followups_failed", error=type(exc).__name__)
            return []
        return parse_variants(text, "", max_variants=self.settings.followups_max)

    async def prepare_context(
        self,
        params: SearchParams,
        *,
        budget: int | None = None,
        domain: str = "auto",
        include: list[str] | None = None,
    ) -> dict[str, object]:
        """Run stages 3-10 (Search -> Scrape -> Chunk -> Rerank -> Context Pack)
        without calling an internal LLM.

        Designed for external systems that already have their own LLM and want
        MetaSearch to act as their institutional RAG & multi-domain context engine.
        """
        from app.retrieval.domain_intelligence import build_domain_analysis_preview

        started = time.perf_counter()
        normalized = normalize_query(params.query)
        domain_info = build_domain_analysis_preview(normalized, requested_domain=domain)
        inferred_cats = sorted(
            set(params.categories or ["general"])
            | infer_categories_from_query(normalized, news=params.news)
        )
        outcome = await self.search.run(params)
        if not outcome.results:
            raise _no_results(outcome.statuses)
        outcome = _on_topic(outcome, params.query)

        sources = [
            {
                "url": r.url,
                "title": r.title,
                "domain": r.domain,
                "score": round(r.score, 4),
                **_data_marks(r),
            }
            for r in outcome.results
        ]
        budget_ctx = get_current_budget()
        scrape_timeout = (
            budget_ctx.stage("scrape", 6.0) if budget_ctx else self.settings.scrape_timeout_s
        )
        with _stage("scrape"):
            try:
                async with asyncio.timeout(max(0.05, float(scrape_timeout)) + 0.15):
                    pages = await self.scraper.scrape_many(
                        [r.url for r in outcome.results], timeout_s=scrape_timeout
                    )
            except TimeoutError:
                pages = [
                    PageFailure(url=r.url, status="failed", error="scrape stage deadline exceeded")
                    for r in outcome.results
                ]
        ok_pages = [p for p in pages if isinstance(p, PageContent)]

        scored_chunks = await self._score_chunks(normalized, outcome.results, ok_pages)
        scored_chunks = await self._merge_space_chunks(normalized, params, scored_chunks)
        if not scored_chunks:
            raise MetaSearchError(
                ErrorCode.NO_RESULTS,
                "Search returned results but none could be scraped for context preparation",
                details={"engines_status": _status_map(outcome.statuses)},
            )

        chunks, rerank_info = await self._rerank_info(normalized, scored_chunks)
        eff_budget = budget or self.settings.answer_context_budget
        counter = make_counter(self.settings)
        skill_sel = (
            select_skill(
                normalized,
                requested_domain=domain,
                deep=params.deep,
                min_words_deep=self.settings.adaptive_router_min_words_deep,
            )
            if self.settings.skill_orchestration_enabled
            else None
        )
        comp_outcome = await run_cpu(
            compress_chunks,
            chunks,
            query=normalized,
            budget=eff_budget,
            count=counter,
            enabled=self.settings.context_compression_enabled,
            min_chunks=self.settings.context_compression_min_chunks,
            profile=skill_sel.compression_profile if skill_sel else "balanced",
        )
        included = await run_cpu(
            build_context,
            comp_outcome.chunks,
            budget=eff_budget,
            count=counter,
        )
        context_md = render_context(included)
        messages = build_messages(
            normalized,
            included,
            skill_prompt=skill_sel.prompt_instruction if skill_sel else "",
            language=answer_language(params.query, params.lang),
        )
        latency_ms = int((time.perf_counter() - started) * 1000)

        by_url: dict[str, ScoredResult] = {r.url: r for r in outcome.results}
        page_by_url: dict[str, PageContent] = {}
        for page in ok_pages:
            page_by_url[page.url] = page
            page_by_url.setdefault(page.final_url, page)

        def chunk_marks(url: str) -> dict[str, object]:
            result = by_url.get(url)
            page = page_by_url.get(url)
            marks = _data_marks(result) if result is not None else dict(_EMPTY_MARKS)
            # A chunk read from a fetched page is verifiable at that page; a snippet-only
            # chunk has no fetch time and keeps whatever the engine reported.
            if page is not None:
                marks["source_url"] = marks["source_url"] or page.final_url
                marks["fetched_at"] = _iso(page.fetched_at)
            return marks

        wanted = set(include or _DEFAULT_CONTEXT_INCLUDE)
        payload: dict[str, object] = {
            "query_id": str(outcome.query_id),
            "normalized_query": normalized,
            "inferred_categories": inferred_cats,
            "domain_intelligence": domain_info,
            "context_md": context_md,
            "system_prompt": SYSTEM_PROMPT,
            "messages": messages,
            "compression": comp_outcome.stats.to_dict(),
            "rerank": rerank_info,
            "skill": skill_sel.to_dict() if skill_sel is not None else None,
            "chunks": [
                {
                    "n": n,
                    "chunk_id": chunk.id,
                    "url": chunk.document_url,
                    "title": chunk.source_title,
                    "heading_path": chunk.heading_path,
                    "content": chunk.content,
                    "word_count": chunk.word_count,
                    # docs/36 X2: span in the extracted text (None = not located).
                    "start_offset": chunk.start_offset,
                    "end_offset": chunk.end_offset,
                    "page": chunk.page,
                    **chunk_marks(chunk.document_url),
                }
                for n, chunk in included
            ],
            "sources": sources,
            "engines_status": [
                {
                    "engine": s.engine,
                    "status": s.status,
                    "results": s.results,
                    "ms": s.ms,
                    "error": s.error,
                }
                for s in outcome.statuses
            ],
            "latency_ms": latency_ms,
            "complete": outcome.complete and bool(ok_pages),
        }
        for part in _OPTIONAL_CONTEXT_PARTS - wanted:
            payload.pop(part, None)
        return payload

    async def _finalize_answer(
        self,
        *,
        pages: list[PageContent],
        chunks: list[Chunk],
        answer_id: uuid.UUID,
        query_id: uuid.UUID,
        content_md: str,
        model: str,
        usage: Usage,
        latency_ms: int,
        citations: list[tuple[int, str, str, str | None]],
        query: str,
        status: str = "complete",
        cacheable: bool = True,
        semantic_cacheable: bool = False,
    ) -> None:
        if pages:
            await persist.persist_pages_async(pages, chunks)
        await persist.persist_answer(
            answer_id=answer_id,
            query_id=query_id,
            content_md=content_md,
            model=model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cost_usd=usage.cost_usd(model),
            latency_ms=latency_ms,
            citations=citations,
            status=status,
        )
        # Audit round 10 P1: financial/news answers must not enter the 7-day
        # L2 semantic cache — the row carries no freshness metadata, so a
        # near-identical future query would replay stale quantitative content
        # (same DAT-10 rule as the L1 guard above). The caller decides: it has
        # params.
        if cacheable and semantic_cacheable and self.embedder is not None and self.embedder.enabled:
            await self._semantic_cache_store(query, answer_id, model)

    # -- rerank ------------------------------------------------------------

    async def _rerank(self, query: str, scored_chunks: list[tuple[float, Chunk]]) -> list[Chunk]:
        chunks, _info = await self._rerank_info(query, scored_chunks)
        return chunks

    async def _rerank_info(
        self, query: str, scored_chunks: list[tuple[float, Chunk]]
    ) -> tuple[list[Chunk], dict[str, Any]]:
        """Rerank and say what actually happened (docs/36 §17, XERJ ``_rerank.applied``).

        A configured reranker that fails open used to be invisible to the caller;
        now ``applied=false`` + ``reason`` travel with the answer/context.
        """
        name = str(getattr(self.reranker, "name", type(self.reranker).__name__))
        try:
            with _stage("rerank"):
                chunks = await self.reranker.rerank(query, scored_chunks)
            return chunks, {"reranker": name, "applied": True, "reason": None}
        except RerankerUnavailable as exc:
            logger.warning("rerank_fallback_heuristic", reason=str(exc)[:120])
            return heuristic_order(scored_chunks), {
                "reranker": name,
                "applied": False,
                "reason": str(exc)[:200],
            }

    async def _score_chunks(
        self, query: str, results: list[ScoredResult], pages: list[PageContent]
    ) -> list[tuple[float, Chunk]]:
        return await run_cpu(_score_chunks_sync, query, results, pages)

    async def _merge_space_chunks(
        self,
        query: str,
        params: SearchParams,
        scored_chunks: list[tuple[float, Chunk]],
    ) -> list[tuple[float, Chunk]]:
        """Pull indexed Space chunks via hybrid dense+sparse retrieval (bounded, fail-open)."""
        if not params.space or not self.settings.spaces_enabled:
            return scored_chunks
        try:
            from app.retrieval.hybrid import hybrid_chunk_search

            owner = current_api_key_id.get() or "anonymous"
            domains = list(params.include_domains) if params.include_domains else None

            async def _fetch_hybrid() -> list[dict[str, Any]]:
                async with get_sessionmaker()() as session:
                    return await hybrid_chunk_search(
                        session,
                        query,
                        k=6,
                        domains=domains,
                        owner=owner,
                    )

            rows = await asyncio.wait_for(_fetch_hybrid(), timeout=1.5)
        except Exception:
            return scored_chunks

        if not rows:
            return scored_chunks
        existing_ids = {c.id for _, c in scored_chunks}
        merged = list(scored_chunks)
        for idx, item in enumerate(rows):
            cid = str(item.get("chunk_id") or "")
            if cid in existing_ids:
                continue
            existing_ids.add(cid)
            content = str(item.get("content") or "")
            if not content:
                continue
            ch = Chunk(
                id=cid or str(uuid.uuid4()),
                document_url=str(item.get("url") or ""),
                position=int(item.get("position") or 1),
                heading_path=str(item.get("heading_path") or ""),
                content=content,
                word_count=len(content.split()),
                source_title=str(item.get("title") or ""),
            )
            boost = max(0.55, 0.88 - idx * 0.04)
            merged.append((boost, ch))
        merged.sort(key=lambda pair: -pair[0])
        return merged

    # -- answer cache (L1 + L2) ---------------------------------------------

    async def _cache_hit(
        self, params: SearchParams, model: str, *, domain: str = "auto"
    ) -> AsyncIterator[Event] | None:
        """Return a replay generator when L1 or L2 has a fresh answer."""
        if _has_domain_filter(params):
            return None  # the answer cache is keyed without domain filters
        query = normalize_query(params.query)
        # v2.5: answer cache is per-key personalized (boosts change the context).
        owner = current_api_key_id.get() or "anonymous"
        pers = rules_signature(
            await load_boosts(owner, max_per_key=self.settings.boosts_max_per_key)
        )
        if self.cache is not None:
            payload = await self.cache.get_json(
                answer_cache_key(
                    query,
                    model=model,
                    lang=params.lang,
                    k=params.k,
                    categories=params.categories,
                    freshness_days=params.freshness_days,
                    engines=params.engines,
                    news=params.news,
                    deep=params.deep,
                    personalization=pers,
                    # docs/29 P1-3 (audit B#5): domain changes the system
                    # prompt + compression profile — a domain-less key would
                    # replay a finance-rubric answer for a legal query.
                    domain=domain,
                )
            )
            if payload and payload.get("answer_md"):
                CACHE_EVENTS.labels(kind="answer", outcome="hit").inc()
                return self._replay(payload)
            CACHE_EVENTS.labels(kind="answer", outcome="miss").inc()
        # Deep answers must never replay from the L2 semantic cache: a
        # semantically-similar SHALLOW answer would be served as deep (audit
        # v2.4 round 9 — the row does not carry deep/lang/k).
        if params.deep:
            return None
        # Pass 1 P1: space-restricted answers resolve their scope INSIDE
        # _personalize (post-cache) — replaying a cached one would serve
        # out-of-scope content and skip the space 404 validation.
        if getattr(params, "space", None):
            return None
        # Audit round 10 P1: financial/news answers live under DAT-10 and the
        # 15-min news TTL — a cosine-similar week-old row must never replay
        # for them (the semantic row carries no freshness metadata).
        inferred = infer_categories_from_query(params.query, news=params.news)
        if params.news or "financial" in inferred or "news" in inferred:
            return None
        payload = await self._semantic_lookup(query)
        if payload is not None:
            CACHE_EVENTS.labels(kind="semantic", outcome="hit").inc()
            return self._replay(payload)
        return None

    def _replay(self, payload: dict) -> AsyncIterator[Event]:
        async def _gen() -> AsyncIterator[Event]:
            yield ("sources", {"sources": payload.get("sources") or []})
            text = str(payload.get("answer_md") or "")
            for i in range(0, len(text), 24):
                yield ("token", {"t": text[i : i + 24]})
            yield (
                "citations",
                {"citations": payload.get("citations") or [], "invalid_markers": []},
            )
            if payload.get("follow_ups"):
                yield ("follow_ups", {"follow_ups": payload["follow_ups"]})
            if payload.get("council"):
                yield ("council", payload["council"])
            yield (
                "done",
                {
                    "answer_id": str(payload.get("answer_id") or uuid.uuid4()),
                    "latency_ms": 0,
                    "status": str(payload.get("status") or "complete"),
                    "model": str(payload.get("model") or ""),
                    "cached": True,
                    "complete": bool(payload.get("complete", True)),
                    **({"council": payload["council"]} if payload.get("council") else {}),
                },
            )

        return _gen()

    async def _cache_store(
        self,
        params: SearchParams,
        model: str,
        answer_id: uuid.UUID,
        answer_md: str,
        citations: list[dict],
        sources: list[dict],
        follow_ups: list[str] | None = None,
        domain: str = "auto",
    ) -> None:
        if self.cache is None or not answer_md or _has_domain_filter(params):
            return
        # Pass 1 P1: a space-restricted answer resolves its scope post-cache —
        # storing it under a shared key would replay out-of-scope content for
        # plain queries (read side already skips; the store must too).
        if getattr(params, "space", None):
            return
        categories = set(params.categories or [])
        if categories == {"general"} or params.news:
            categories |= infer_categories_from_query(params.query, news=params.news)
        max_age_s = getattr(params, "max_age_s", None)
        if "financial" in categories and max_age_s is None:
            # DAT-10: Dynamic financial answers must not be cached without max_age_s
            return
        # The max_age_s valve (round 10): when the caller bounds acceptable
        # staleness, cache with that TTL so the answer can actually be reused
        # inside its freshness window instead of recomputing every request.
        owner = current_api_key_id.get() or "anonymous"
        pers = rules_signature(
            await load_boosts(owner, max_per_key=self.settings.boosts_max_per_key)
        )
        await self.cache.set_json(
            answer_cache_key(
                normalize_query(params.query),
                model=model,
                lang=params.lang,
                k=params.k,
                categories=params.categories,
                freshness_days=params.freshness_days,
                engines=params.engines,
                news=params.news,
                deep=params.deep,
                personalization=pers,
                domain=domain,
            ),
            {
                "answer_id": str(answer_id),
                "cached_at": time.time(),
                "answer_md": answer_md,
                "citations": citations,
                "sources": sources,
                "model": model,
                "status": "complete",
                "complete": True,
                "follow_ups": follow_ups or [],
            },
            ttl_s=(
                min(self.settings.cache_answer_ttl_s, max_age_s)
                if max_age_s
                else self.settings.cache_answer_ttl_s
            ),
        )

    async def _semantic_lookup(self, query: str) -> dict | None:
        """L2: pgvector cosine > threshold on the semantic_cache table."""
        if (
            self.embedder is None
            or not self.embedder.enabled
            or self.settings.database_url.startswith("sqlite")
        ):
            return None
        try:
            vector = await self.embedder.embed(query)
        except EmbeddingError as exc:
            logger.warning("semantic_lookup_skipped", reason=str(exc)[:120])
            return None
        max_distance = 1.0 - self.settings.semantic_cache_threshold
        try:
            async with get_sessionmaker()() as session:
                row = (
                    await session.execute(
                        select(SemanticCache.answer_id, Answer.content_md, Answer.model)
                        .join(Answer, Answer.id == SemanticCache.answer_id)
                        .where(
                            SemanticCache.query_embedding.cosine_distance(vector) <= max_distance,
                            SemanticCache.expires_at > func.now(),
                        )
                        .order_by(SemanticCache.query_embedding.cosine_distance(vector))
                        .limit(1)
                    )
                ).first()
            if row is None or not row[1]:
                CACHE_EVENTS.labels(kind="semantic", outcome="miss").inc()
                return None
        except Exception as exc:
            logger.warning("semantic_lookup_failed", error=type(exc).__name__)
            return None
        answer_id, content_md, model = row
        if answer_id is None:
            return None
        # No L1 re-lookup here (audit round 10): the original request's key
        # shape (lang/k/categories/...) is unknown from an L2 row, so a
        # default-shape lookup was a near-always miss. Always rebuild
        # citations from the DB — it is the honest and correct path.
        # No L1 payload for this answer: rebuild citations from the DB so the
        # replayed answer still carries its sources.
        citations = await persist.load_citations(answer_id)
        return {
            "answer_id": str(answer_id),
            "answer_md": content_md,
            "citations": citations,
            "sources": [
                {"url": c["url"], "title": c["title"], "domain": _domain(c["url"])}
                for c in citations
            ],
            "model": model or "",
        }

    async def _semantic_cache_store(self, query: str, answer_id: uuid.UUID, model: str) -> None:
        if (
            self.embedder is None
            or not self.embedder.enabled
            or self.settings.database_url.startswith("sqlite")
        ):
            return
        try:
            vector = await self.embedder.embed(query)
            if len(vector) != EMBEDDING_DIM:
                return
            async with get_sessionmaker()() as session:
                session.add(
                    SemanticCache(
                        query_text=query,
                        query_embedding=vector,
                        answer_id=answer_id,
                        model=model,
                        expires_at=datetime.now(UTC) + timedelta(days=7),
                    )
                )
                await session.commit()
        except Exception as exc:
            logger.warning("semantic_cache_write_failed", error=type(exc).__name__)


def _log_background(task: asyncio.Task) -> None:
    _background_tasks.discard(task)
    if task.done() and not task.cancelled():
        exc = task.exception()
        if exc is not None:
            logger.warning("background_task_failed", error=type(exc).__name__)


def _no_results(statuses: list[EngineStatus]) -> MetaSearchError:
    return MetaSearchError(
        ErrorCode.NO_RESULTS,
        "All engines failed or returned no results",
        details={"engines_status": _status_map(statuses)},
    )


def _status_map(statuses: list[EngineStatus]) -> dict[str, str]:
    return {s.engine: s.status for s in statuses}


def _on_topic(outcome: SearchOutcome, query: str) -> SearchOutcome:
    """docs/36 §20 Q1: off-topic results are neither scraped nor put in the prompt.

    A copy: the cached search outcome is shared and must stay untouched."""
    kept, dropped = drop_off_topic(query, list(outcome.results))
    if not dropped:
        return outcome
    OFF_TOPIC_DROPPED.inc(dropped)
    logger.info("context_off_topic_dropped", dropped=dropped, kept=len(kept))
    return dataclasses.replace(outcome, results=kept)


def _llm_scarce(gateway: Any) -> bool:
    """docs/36 A0b: True when the gateway's provider serves one request at a time."""
    probe = getattr(gateway, "is_scarce", None)
    try:
        return bool(probe()) if callable(probe) else False
    except Exception:  # resolving the target must never break the request
        return False


def _prompt_limit(gateway: Any) -> int | None:
    probe = getattr(gateway, "prompt_char_limit", None)
    try:
        limit = probe() if callable(probe) else None
    except Exception:
        return None
    return int(limit) if isinstance(limit, int) and limit > 0 else None


def _fit_prompt(
    included: list[tuple[int, Chunk]],
    build: Callable[[list[tuple[int, Chunk]]], list[dict[str, str]]],
    limit: int | None,
) -> tuple[list[tuple[int, Chunk]], list[dict[str, str]]]:
    """docs/36 A0: drop trailing sources until the prompt fits ``limit`` chars.

    Trailing = lowest-ranked, and dropping a suffix keeps every remaining [n]
    marker stable. At least one source is kept; if that alone is too big, its
    text is cut so the prompt fits (an answer from a clipped source beats a 413).
    """
    messages = build(included)
    if limit is None:
        return included, messages
    budget = int(limit * 0.95)  # provider counting differs slightly from ours
    while prompt_chars(messages) > budget and len(included) > 1:
        included = included[:-1]
        messages = build(included)
    if prompt_chars(messages) > budget and included:
        idx, chunk = included[0]
        over = prompt_chars(messages) - budget
        keep = max(200, len(chunk.content) - over)
        included = [(idx, dataclasses.replace(chunk, content=chunk.content[:keep]))]
        messages = build(included)
    return included, messages


def _domain(url: str) -> str:
    from urllib.parse import urlsplit

    return (urlsplit(url).hostname or "").lower()
