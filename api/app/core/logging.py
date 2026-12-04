"""structlog configuration with request-scoped context."""

from __future__ import annotations

import contextlib
import logging
import sys
from typing import Any

import structlog

from app.config import get_settings

_configured = False


def _force_utf8_stdio() -> None:
    """Windows Lite runtime: stdout/stderr default to the legacy cp1252 codepage,
    so any log line with Vietnamese text raises UnicodeEncodeError ("---
    Logging error ---" spam in .lite.err.log, seen live 2026-11-21). Reconfigure
    both streams to UTF-8 once, never-crash (errors="replace")."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        with contextlib.suppress(Exception):  # exotic stream implementations
            reconfigure(encoding="utf-8", errors="replace")


def configure_logging() -> None:
    """Configure structlog + stdlib logging once per process."""
    global _configured
    if _configured:
        return

    _force_utf8_stdio()

    settings = get_settings()
    level = getattr(logging, settings.log_level.upper(), logging.INFO)

    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=level)
    # docs/37 B4: records that bypass structlog (uvicorn, httpx) are redacted too.
    from app.core.redact import RedactingFilter, install_record_factory, structlog_redactor

    install_record_factory()

    for handler in logging.getLogger().handlers:
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(RedactingFilter())

    shared: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog_redactor,  # last before rendering: covers exception text as well
    ]
    renderer: Any = (
        structlog.processors.JSONRenderer()
        if settings.log_json
        else structlog.dev.ConsoleRenderer(colors=False)
    )

    structlog.configure(
        processors=[*shared, renderer],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )
    _configured = True


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Return a bound logger, configuring structlog on first use."""
    configure_logging()
    return structlog.get_logger(name)
