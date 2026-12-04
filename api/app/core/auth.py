"""API key authentication + Redis sliding-window rate limit (docs/01 FR-14).

Design:
- Keys are generated as ``msk_<32 hex>``, stored as sha256 hashes with a
  short ``key_prefix`` for identification (sha256 is appropriate: keys are
  high-entropy secrets, not passwords).
- ``AUTH_ENABLED=false`` (default) keeps local dev and the Web UI open —
  enforcement is opt-in for exposed deployments; when enabled, every /v1
  request must carry ``Authorization: Bearer msk_...``.
- Rate limit: sliding window per key over Redis (ZSET). Redis unavailable ->
  limit enforced via bounded in-process sliding window — availability beats
  strictness for cross-worker sharing, while authentication itself fails closed
  (a dead DB with auth on returns 401 rather than letting traffic through).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import secrets
import time
from collections import deque
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from sqlalchemy import select

from app.cache import get_redis, mark_redis_down
from app.config import get_settings
from app.core.errors import ErrorCode, MetaSearchError
from app.core.logging import get_logger
from app.db.models import ApiKey as ApiKeyRow
from app.db.session import get_sessionmaker

logger = get_logger(__name__)

_KEY_PREFIX_LEN = 12  # "msk_" + 8 hex
_window_warned = False


# WP-11 SEC-04: the owner key id for the current request, read by persist
# layers so data is stamped with its creator and filtered by it.
current_api_key_id: ContextVar[str | None] = ContextVar("current_api_key_id", default=None)
current_role: ContextVar[str] = ContextVar("current_role", default="user")
current_auth_context: ContextVar[AuthContext | None] = ContextVar(
    "current_auth_context", default=None
)


def validate_startup_auth(
    *, api_host: str, auth_enabled: bool, environment: str, dev_anon_admin: bool
) -> list[str]:
    """SEC-03: refuse unsafe bind/auth combinations at startup.

    Returns a list of human-readable problems; empty means safe to start.
    """
    problems: list[str] = []
    loopback = api_host in ("127.0.0.1", "localhost", "::1")
    if not loopback and not auth_enabled:
        problems.append(
            f"API_HOST={api_host} exposes the service beyond loopback while "
            "AUTH_ENABLED=false. Set AUTH_ENABLED=true or bind 127.0.0.1."
        )
    if environment == "prod" and not auth_enabled:
        problems.append("ENVIRONMENT=prod requires AUTH_ENABLED=true.")
    if dev_anon_admin and not loopback:
        problems.append("DEV_ANON_ADMIN=true is only allowed on loopback binds.")
    return problems


@dataclass(slots=True)
class AuthContext:
    key_id: str
    name: str | None
    role: str
    rate_limit_rpm: int
    max_concurrent: int = 5


def generate_key() -> tuple[str, str, str]:
    """Return (plaintext_key, sha256_hash, key_prefix)."""
    plaintext = f"msk_{secrets.token_hex(16)}"
    return plaintext, hash_key(plaintext), plaintext[:_KEY_PREFIX_LEN]


def hash_key(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()  # nosec B324


async def create_key(
    name: str,
    *,
    role: str = "user",
    rate_limit_rpm: int = 60,
    max_concurrent: int = 5,
    expires_at=None,
) -> tuple[str, str]:
    """Create an API key; returns (plaintext, key_prefix)."""
    plaintext, key_hash, key_prefix = generate_key()
    async with get_sessionmaker()() as session:
        session.add(
            ApiKeyRow(
                key_hash=key_hash,
                key_prefix=key_prefix,
                name=name,
                role=role,
                rate_limit_rpm=rate_limit_rpm,
                max_concurrent=max_concurrent,
                expires_at=expires_at,
                enabled=True,
            )
        )
        await session.commit()
    # Audit round 10: the authenticate path may have negative-cached this
    # hash in the window before the create committed — drop any stale entry
    # so a freshly created key authenticates immediately.
    async with _key_cache_lock:
        _key_cache.pop(key_hash, None)
    return plaintext, key_prefix


_key_cache: dict[str, tuple[AuthContext | None, float]] = {}
_key_cache_lock = asyncio.Lock()
_CACHE_TTL_S = 60.0
_KEY_CACHE_MAX = 2048


async def authenticate(bearer: str | None) -> AuthContext:
    """Resolve the Bearer key to an AuthContext; 401 when invalid/disabled."""
    settings = get_settings()
    if not bearer or not bearer.startswith("msk_"):
        raise _unauthorized("missing or malformed API key")
    key_hash = hash_key(bearer)

    cached = _key_cache.get(key_hash)
    now = time.monotonic()
    if cached and now - cached[1] < _CACHE_TTL_S:
        if cached[0] is None:
            raise _unauthorized("unknown API key")
        return cached[0]

    try:
        now_utc = datetime.now(UTC)
        async with get_sessionmaker()() as session:
            row = (
                await session.execute(
                    select(ApiKeyRow).where(
                        ApiKeyRow.key_hash == key_hash,
                        ApiKeyRow.enabled.is_(True),
                        # SEC fix: expired keys must be rejected at the DB level.
                        (ApiKeyRow.expires_at.is_(None)) | (ApiKeyRow.expires_at > now_utc),
                    )
                )
            ).scalar_one_or_none()
    except Exception as exc:
        # Auth enabled + DB unavailable -> fail closed AND signal a server
        # problem (503), not a bad key (401).
        logger.warning("auth_db_unavailable", error=type(exc).__name__)
        raise MetaSearchError(
            ErrorCode.INTERNAL,
            "authentication backend unavailable",
            status_code=503,
        ) from exc

    if row is None:
        await _cache_put(key_hash, None)
        raise _unauthorized("unknown API key")
    ctx = AuthContext(
        key_id=str(row.id),
        name=row.name,
        role=row.role or "user",
        rate_limit_rpm=int(row.rate_limit_rpm or settings.rate_limit_rpm),
        max_concurrent=int(getattr(row, "max_concurrent", 5) or 5),
    )
    await _cache_put(key_hash, ctx)
    return ctx


async def _cache_put(key_hash: str, ctx: AuthContext | None) -> None:
    now = time.monotonic()
    async with _key_cache_lock:
        if len(_key_cache) >= _KEY_CACHE_MAX:
            expired = [k for k, (_, ts) in _key_cache.items() if now - ts >= _CACHE_TTL_S]
            for k in expired:
                _key_cache.pop(k, None)
            if len(_key_cache) >= _KEY_CACHE_MAX:
                _key_cache.pop(next(iter(_key_cache)), None)
        _key_cache[key_hash] = (ctx, now)


def _unauthorized(message: str) -> MetaSearchError:
    return MetaSearchError(ErrorCode.UNAUTHORIZED, message)


# -- sliding window rate limit -------------------------------------------------


# Each hit is (timestamp, cost); older entries may still be bare timestamps.
_local_windows: dict[str, deque[tuple[float, int] | float]] = {}
_LOCAL_WINDOW_MAX = 10_000


def reset_rate_limit_windows() -> None:
    """Clear in-memory sliding windows (for test isolation)."""
    _local_windows.clear()


def _local_rate_limit(
    ctx: AuthContext, *, cost: int = 1, limit: int, window_s: int
) -> tuple[bool, int, int]:
    """In-process sliding window — Lite profile / Redis-down fallback.

    Per-worker only (multi-worker deployments should run Redis); bounded to
    keep memory flat under abuse.
    Returns (ok, remaining, retry_after_s).
    """
    now = time.monotonic()
    raw_hits = _local_windows.setdefault(ctx.key_id, deque())
    cutoff = now - window_s
    while raw_hits:
        first = raw_hits[0]
        ts = first[0] if isinstance(first, tuple) else first
        if ts < cutoff:
            raw_hits.popleft()
        else:
            break

    current_weight = sum(item[1] if isinstance(item, tuple) else 1 for item in raw_hits)
    if current_weight + cost > limit:
        first_hit = raw_hits[0] if raw_hits else now
        oldest_ts = first_hit[0] if isinstance(first_hit, tuple) else first_hit
        retry_after = max(1, int(oldest_ts + window_s - now + 0.999))
        return False, max(limit - current_weight, 0), retry_after

    raw_hits.append((now, cost))
    remaining = max(limit - (current_weight + cost), 0)
    if len(_local_windows) > _LOCAL_WINDOW_MAX:
        # docs/29 DEFER-A (audit B#20): clear() reset EVERY caller's quota
        # at once — drop already-expired windows first, then evict oldest.
        def _last_ts(entries: Sequence[Any]) -> float:
            last = entries[-1] if entries else now
            return float(last[0] if isinstance(last, tuple) else last)

        expired = [k for k, entries in _local_windows.items() if _last_ts(entries) < cutoff]
        for stale_key in expired:
            _local_windows.pop(stale_key, None)
        if len(_local_windows) > _LOCAL_WINDOW_MAX:
            overflow = len(_local_windows) - _LOCAL_WINDOW_MAX
            oldest = sorted(_local_windows.items(), key=lambda kv: _last_ts(kv[1]))[:overflow]
            for stale_key, _ in oldest:
                _local_windows.pop(stale_key, None)
    return True, remaining, 0


async def check_rate_limit(
    ctx: AuthContext, *, cost: int = 1, window_s: int = 60
) -> dict[str, Any]:
    """Sliding-window rate limit: Redis first, in-process fallback second.

    Supports weighted request costs (e.g. answer=5, context=3, search=1, research=20).
    Calculates dynamic Retry-After from the oldest active entry.
    """
    global _window_warned
    limit = max(ctx.rate_limit_rpm, 1)
    headers = {"X-RateLimit-Limit": str(limit)}
    client = get_redis()
    if client is None:
        ok, remaining, retry_after = _local_rate_limit(
            ctx, cost=cost, limit=limit, window_s=window_s
        )
        headers["X-RateLimit-Remaining"] = str(remaining)
        if not ok:
            headers["Retry-After"] = str(retry_after)
            raise MetaSearchError(
                ErrorCode.RATE_LIMITED,
                "rate limit exceeded",
                details={"limit": limit, "window_s": window_s, "backend": "local"},
                headers=headers,
            ) from None
        return headers
    try:
        now_ms = int(time.time() * 1000)
        window_ms = window_s * 1000
        key = f"rl:{ctx.key_id}"
        # Audit round 10 P2: pre-check the window WITHOUT writing. Zadding the
        # full cost before the limit check made every 429 consume quota — a
        # cost=20 poller over the limit kept itself locked out forever.
        # getattr guard: thin test doubles may not implement zcard — skip the
        # pre-check there (real redis-py clients always have it).
        zcard = getattr(client, "zcard", None)
        current = (await zcard(key)) if callable(zcard) else 0
        if current >= limit:
            oldest = await client.zrange(key, 0, 0, withscores=True)
            retry_after_pre = window_s
            if oldest and isinstance(oldest[0], (list, tuple)) and len(oldest[0]) > 1:
                retry_after_pre = max(1, int((oldest[0][1] + window_ms - now_ms) / 1000.0 + 0.999))
            headers["X-RateLimit-Remaining"] = "0"
            headers["Retry-After"] = str(retry_after_pre)
            raise MetaSearchError(
                ErrorCode.RATE_LIMITED,
                "rate limit exceeded",
                details={"limit": limit, "window_s": window_s},
                headers=headers,
            )
        async with client.pipeline(transaction=True) as pipe:
            pipe.zremrangebyscore(key, 0, now_ms - window_ms)
            for i in range(cost):
                pipe.zadd(key, {f"{now_ms}:{secrets.token_hex(4)}:{i}": now_ms})
            pipe.zcard(key)
            has_zrange = hasattr(pipe, "zrange")
            if has_zrange:
                pipe.zrange(key, 0, 0, withscores=True)
            pipe.expire(key, window_s + 1)
            results = await pipe.execute()
        count = int(results[1 + cost] or 0)
        oldest_raw = results[2 + cost] if (has_zrange and len(results) > (2 + cost)) else None
        oldest_items = oldest_raw if isinstance(oldest_raw, (list, tuple)) else []
        if oldest_items and isinstance(oldest_items[0], (list, tuple)) and len(oldest_items[0]) > 1:
            oldest_ms = oldest_items[0][1]
            retry_after = max(1, int((oldest_ms + window_ms - now_ms) / 1000.0 + 0.999))
        else:
            retry_after = window_s
        headers["X-RateLimit-Remaining"] = str(max(limit - count, 0))
        if count > limit:
            headers["Retry-After"] = str(retry_after)
            raise MetaSearchError(
                ErrorCode.RATE_LIMITED,
                "rate limit exceeded",
                details={"limit": limit, "window_s": window_s},
                headers=headers,
            )
        return headers
    except MetaSearchError:
        raise
    except Exception as exc:
        mark_redis_down()
        if not _window_warned:
            logger.warning("rate_limit_redis_unavailable", error=type(exc).__name__)
            _window_warned = True
        ok, remaining, retry_after = _local_rate_limit(
            ctx, cost=cost, limit=limit, window_s=window_s
        )
        headers["X-RateLimit-Remaining"] = str(remaining)
        if not ok:
            headers["Retry-After"] = str(retry_after)
            raise MetaSearchError(
                ErrorCode.RATE_LIMITED,
                "rate limit exceeded",
                details={"limit": limit, "window_s": window_s, "backend": "local"},
                headers=headers,
            ) from exc
        return headers


async def _request_item_count(request: Request) -> int:
    """Best-effort payload item count for proportional rate costs.

    Awaits the body ONCE — starlette caches ``request._body``, so the
    endpoint's later ``request.json()`` reuses it. Counts a top-level JSON
    array or a known list field; on any parse failure returns 0 (the caller's
    base cost still applies)."""
    import json as _json

    try:
        raw = await request.body()
        if not raw:
            return 0
        data = _json.loads(raw)
        if isinstance(data, list):
            return len(data)
        if isinstance(data, dict):
            for key in ("symbols", "items", "queries"):
                val = data.get(key)
                if isinstance(val, list):
                    return len(val)
        return 0
    except Exception:
        return 0


# Review F-02: weights live in ONE declarative table instead of an if/elif chain. A route
# that calls an LLM/TTS or fans out to many fetches MUST have an entry here, otherwise it
# silently bills 1 unit (tests/test_w5_guardrails.py fails when an expensive route is
# missing). Matching is by path suffix + method, so prefixed mounts are covered too.
# (path suffix, method or None for any method, cost)
_STATIC_ROUTE_COSTS: tuple[tuple[str, str | None, int], ...] = (
    ("/answer", None, 5),
    ("/context", None, 3),
    ("/research", "POST", 20),
    ("/tts/synthesize", "POST", 5),  # upstream synthesis can take seconds (docs/17)
    ("/podcast/briefing", "POST", 5),  # server-side synthesis of a whole digest (docs/18 D)
    ("/podcast/personal", "POST", 5),  # multi-query search + synthesis (docs/24 P2-5)
    ("/llm/council", "POST", 10),  # up to 6 LLM candidates + cross-review + synthesis
    ("/graph/build", "POST", 10),  # up to kg_max_docs_per_build LLM extractions
    ("/graph/query", "POST", 2),  # optional LLM answer over the subgraph
    ("/market/ohlcv", "POST", 2),  # one upstream feed call + possible SSI fallback
    ("/market/sentiment", "POST", 8),  # PASS-2 P1-3: up to 22 pipeline sub-searches/fan-out
    ("/market/news-wire", "POST", 3),  # multi-source RSS/HTML/search wire aggregation + dedup
    ("/hybrid", "POST", 2),  # F5: embeds query via upstream API when EMBEDDING_L2 != off
    ("/crawl", "POST", 8),  # crawl fans out to dozens of guarded fetches (also Spaces crawl)
    ("/map", "POST", 3),  # sitemap/HTML discovery
    # docs/34 (v4.5.0): search + up to 12 guarded scrapes + optional ONE LLM judge call.
    ("/verify", "POST", 4),
    # docs/34: one news fan-out (k<=50) + CPU clustering, no scrape, no LLM.
    ("/timeline", "POST", 2),
)


def static_route_cost(method: str, path: str) -> int | None:
    """Weight for a fixed-cost route, or None when the route has no table entry."""
    clean = path.rstrip("/")
    verb = method.upper()
    for suffix, only_method, weight in _STATIC_ROUTE_COSTS:
        if clean.endswith(suffix) and (only_method is None or only_method == verb):
            return weight
    return None


async def _route_cost(request: Request) -> int:
    """Rate-limit weight for this request (payload-proportional for list endpoints)."""
    path = request.url.path.rstrip("/")
    method = request.method.upper()
    if path.endswith("/fa/compare") and method == "POST":
        # Payload-proportional (audit round 12): flat weights allowed 20 symbols for
        # 3 units - 10-40 upstream fetches.
        return 3 + min(await _request_item_count(request), 20)
    if path.endswith("/market/alerts") and method == "POST":
        # docs/30 Part 2: each symbol fetches OHLCV (VNDIRECT + fallback) —
        # 2 units base + 1 per symbol, capped at 5 (schema cap).
        return 2 + min(await _request_item_count(request), 5)
    if "/briefings/" in path and method == "POST":
        # docs/33 audit P1-3: static suffix matching can never match a
        # mid-path segment — briefings bill via this prefix special-case
        # (engine fan-out + LLM synthesis + council review).
        return 8
    if path.endswith("/market/events") and method == "POST":
        return 3 + min(await _request_item_count(request), 10)
    if path.endswith("/search/batch") and method == "POST":
        # docs/34: N independent searches in one round trip bill N units
        # (schema cap 5) — batching must never be cheaper than looping.
        return max(1, min(await _request_item_count(request), 5))
    if path.endswith("/watchlist/alerts"):
        # docs/29 DEFER-A + PASS-2 P3-1: scale GET weight linearly with
        # WATCHLIST_MAX_ITEMS so raising the cap cannot bypass weighted limits.
        cap = int(getattr(get_settings(), "watchlist_max_items", 20) or 20)
        return min(6 + max(0, cap - 20) // 10, 12)
    return static_route_cost(method, path) or 1


async def authenticate_and_rate_limit(request: Request, *, cost: int | None = None) -> AuthContext:
    """Core authenticator with weighted rate limit check.

    If cost is not explicitly provided, applies route weights per WP-07:
    answer=5, context=3, research=20, search/default=1.
    """
    state = getattr(request, "state", None)
    if state is not None and getattr(state, "auth", None) is not None:
        current_auth_context.set(state.auth)
        return state.auth

    settings = get_settings()
    if not settings.auth_enabled:
        # docs/37 B2/B3: a caller that presents a VALID key is that key, even with auth
        # off - so the Web UI holding an admin key reaches admin routes once
        # DEV_ANON_ADMIN=false. An invalid/expired key is ignored (anonymous, as before)
        # so integrated read-only clients that send an old key keep working.
        # With auth off the key decides the ROLE only, not a rate limit: integrated
        # callers that always sent their key (e.g. a "user" key with 120 rpm) were
        # unlimited here before and must stay so; ANONYMOUS_RATE_LIMIT_RPM keeps
        # applying to keyless callers (an unknown local process).
        keyed = await _optional_key_context(request)
        if keyed is not None:
            current_api_key_id.set(keyed.key_id)
            current_role.set(keyed.role)
            current_auth_context.set(keyed)
            if state is not None:
                state.auth = keyed
            return keyed
        # Anonymous callers get role "user" (SEC-03): admin endpoints require a
        # real key or DEV_ANON_ADMIN=true on a loopback bind.
        # Review F-01: ANONYMOUS_RATE_LIMIT_RPM > 0 puts the anonymous caller under the
        # same weighted window as a keyed caller (0 = single-operator Lite, unlimited).
        anon_rpm = int(getattr(settings, "anonymous_rate_limit_rpm", 0) or 0)
        current_api_key_id.set("anonymous")
        role = "admin" if settings.dev_anon_admin else "user"
        current_role.set(role)
        ctx = AuthContext(key_id="anonymous", name=None, role=role, rate_limit_rpm=anon_rpm)
        current_auth_context.set(ctx)
        anon_headers: dict[str, Any] | None = None
        if anon_rpm > 0:
            anon_cost = cost if cost is not None else await _route_cost(request)
            anon_headers = await check_rate_limit(ctx, cost=anon_cost)
        if state is not None:
            state.auth = ctx
            if anon_headers is not None:
                with contextlib.suppress(Exception):
                    state.rate_limit_headers = anon_headers
        return ctx

    raw_auth = request.headers.get("authorization", "").strip()
    bearer = raw_auth[7:].strip() if raw_auth[:7].lower() == "bearer " else raw_auth
    ctx = await authenticate(bearer)

    if cost is None:
        cost = await _route_cost(request)
    current_api_key_id.set(ctx.key_id)
    current_role.set(ctx.role)
    current_auth_context.set(ctx)
    rl_headers = await check_rate_limit(ctx, cost=cost)
    state = getattr(request, "state", None)
    if state is not None:
        state.auth = ctx
        with contextlib.suppress(Exception):
            state.rate_limit_headers = rl_headers
    return ctx


async def _optional_key_context(request: Request) -> AuthContext | None:
    """The key context for a presented Bearer key, or None (no key / invalid key)."""
    raw_auth = request.headers.get("authorization", "").strip()
    if not raw_auth:
        return None
    bearer = raw_auth[7:].strip() if raw_auth[:7].lower() == "bearer " else raw_auth
    if not bearer:
        return None
    try:
        return await authenticate(bearer)
    except MetaSearchError:
        return None


async def require_api_key(request: Request) -> AuthContext:
    """FastAPI dependency: authenticate + rate limit when AUTH_ENABLED=true."""
    return await authenticate_and_rate_limit(request)


def require_weighted_key(cost: int):
    """FastAPI dependency factory for weighted rate limiting."""

    async def _dependency(request: Request) -> AuthContext:
        return await authenticate_and_rate_limit(request, cost=cost)

    return _dependency


async def require_operator(request: Request) -> AuthContext:
    """Operational and cross-tenant surfaces (review F-05 / F-06 / F-22).

    AUTH_ENABLED=false is the single-operator Lite profile: the one caller IS the
    operator, so nothing is withheld (unlike require_admin, which there also needs
    DEV_ANON_ADMIN). With auth on, an admin key is required.
    """
    ctx = await require_api_key(request)
    if get_settings().auth_enabled and ctx.role != "admin":
        raise MetaSearchError(
            ErrorCode.UNAUTHORIZED,
            "admin role required for this operation",
            status_code=403,
        )
    return ctx


async def require_admin_key(request: Request) -> AuthContext:
    """Strict admin gate for sensitive config surfaces (e.g. ``/v1/meta/full``).

    Unlike ``require_admin`` this ALWAYS demands a real, valid admin API key —
    ``AUTH_ENABLED=false`` and ``DEV_ANON_ADMIN=true`` do NOT grant access, so a
    keyless caller gets 401 (missing/invalid key) or 403 (non-admin key).

    With AUTH_ENABLED=true this is ``require_admin`` (authentication + weighted rate
    limit + admin role) - review P2-1: the strict path must not skip the rate limit.
    """
    if get_settings().auth_enabled:
        return await require_admin(request)
    raw_auth = request.headers.get("authorization", "").strip()
    bearer = raw_auth[7:].strip() if raw_auth[:7].lower() == "bearer " else raw_auth
    ctx = await authenticate(bearer)
    if ctx.role != "admin":
        raise MetaSearchError(
            ErrorCode.UNAUTHORIZED,
            "admin role required for this operation",
            status_code=403,
        )
    current_api_key_id.set(ctx.key_id)
    current_role.set(ctx.role)
    current_auth_context.set(ctx)
    return ctx


async def require_admin(request: Request) -> AuthContext:
    """FastAPI dependency: require an admin role when AUTH_ENABLED=true."""
    ctx = await require_api_key(request)
    if ctx.role != "admin":
        raise MetaSearchError(
            ErrorCode.UNAUTHORIZED,
            "admin role required for this operation",
            status_code=403,
        )
    return ctx
