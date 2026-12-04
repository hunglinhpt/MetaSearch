"""docs/37 B4: secrets never leave the process in logs or error bodies.

Covers ``Authorization: Bearer ...`` values, MetaSearch API keys (``msk_...``) and the
literal value of every configured secret setting (any field ending in ``_key``,
``_token``, ``_secret`` or ``_password``, e.g. ``CUSTOM_LLM_API_KEY``) plus a key set at
runtime through ``PATCH /v1/llm/config``. Applied to structlog events, stdlib log
records (uvicorn, httpx) and the error model's message/details.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from typing import Any

MASK = "***"
_MIN_SECRET_LEN = 8
_SECRET_FIELD_SUFFIXES = ("_key", "_token", "_secret", "_password")
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=:-]{6,}")
_MSK_RE = re.compile(r"\bmsk_[A-Za-z0-9]{8,}\b")
# Query-string credentials some providers use (?key=..., &api_key=..., &token=...).
_QUERY_SECRET_RE = re.compile(r"(?i)([?&](?:key|api_key|apikey|token|access_token)=)[^&\s\"']+")

# One entry holding a STRONG reference to the settings object it was built from: an
# id()-keyed cache could hand a new Settings (after get_settings.cache_clear()) the
# secrets of a dead one that lived at the same address (review P2-2).
_settings_cache: list[tuple[Any, tuple[str, ...]]] = []


def _settings_secrets() -> tuple[str, ...]:
    try:
        from app.config import get_settings

        settings = get_settings()
    except Exception:  # never let redaction break logging
        return ()
    if _settings_cache and _settings_cache[0][0] is settings:
        return _settings_cache[0][1]
    values: list[str] = []
    for name in type(settings).model_fields:
        if not name.endswith(_SECRET_FIELD_SUFFIXES):
            continue
        value = getattr(settings, name, None)
        if isinstance(value, str) and len(value.strip()) >= _MIN_SECRET_LEN:
            values.append(value.strip())
    out = tuple(sorted(set(values), key=len, reverse=True))
    _settings_cache[:] = [(settings, out)]
    return out


def _runtime_secrets() -> tuple[str, ...]:
    """Keys set at runtime: PATCH /v1/llm/config and the council endpoints (review P2-3)."""
    try:
        from app.llm.providers import get_runtime_llm_store

        store = get_runtime_llm_store()
        overrides = [store.get_override(), *(store.get_council_endpoints() or [])]
    except Exception:
        return ()
    keys = {(getattr(o, "api_key", None) or "").strip() for o in overrides if o is not None}
    return tuple(k for k in keys if len(k) >= _MIN_SECRET_LEN)


def secret_values() -> Iterable[str]:
    return (*_runtime_secrets(), *_settings_secrets())


def redact_text(text: str) -> str:
    if not text:
        return text
    out = _BEARER_RE.sub(lambda m: f"{m.group(1)} {MASK}", text)
    out = _MSK_RE.sub(MASK, out)
    out = _QUERY_SECRET_RE.sub(lambda m: f"{m.group(1)}{MASK}", out)
    for secret in secret_values():
        if secret in out:
            out = out.replace(secret, MASK)
    return out


def redact_value(value: Any, _depth: int = 0) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if _depth >= 4:
        return value
    if isinstance(value, dict):
        return {k: redact_value(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, list | tuple):
        seq = [redact_value(v, _depth + 1) for v in value]
        return seq if isinstance(value, list) else tuple(seq)
    return value


def structlog_redactor(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """structlog processor: redact every value of the event (keys are code, not data)."""
    return {k: redact_value(v) for k, v in event_dict.items()}


def install_record_factory() -> None:
    """Redact at record creation: uvicorn's loggers keep their own handlers
    (propagate=False), so a filter on the root handler never sees them (review P3-1)."""
    current = logging.getLogRecordFactory()
    if getattr(current, "_metasearch_redacting", False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = current(*args, **kwargs)
        try:
            message = record.getMessage()
        except Exception:
            return record
        cleaned = redact_text(message)
        if cleaned != message:
            record.msg = cleaned
            record.args = ()
        return record

    factory._metasearch_redacting = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)


class RedactingFilter(logging.Filter):
    """stdlib filter for records that bypass structlog (uvicorn, httpx, third parties)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        cleaned = redact_text(message)
        if cleaned != message:
            record.msg = cleaned
            record.args = ()
        return True
