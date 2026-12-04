"""Optional LLM tracing: LangSmith and/or Langfuse (both off by default).

Off unless LANGSMITH_TRACING=true and LANGSMITH_API_KEY are set. When on:
- every Azure OpenAI call is traced (prompt, response, tokens, latency) by
  wrapping the OpenAI client;
- each case run is one parent trace named "process_case", tagged with the
  case ID only (no document text in the trace inputs).

The LLM only ever receives redacted text, so traces hold <PERSON_1>-style
tokens, not PHI. LangSmith is still outside the Microsoft BAA; keep tracing
to synthetic data, or self-host LangSmith, for real member data.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

from app.config import Settings

log = logging.getLogger(__name__)
_enabled = False  # LangSmith
_langfuse = False


def configure_tracing(settings: Settings) -> bool:
    """Export settings to the env vars the LangSmith SDK reads. Returns True if on."""
    global _enabled
    _enabled = False
    if not settings.langsmith_tracing:
        os.environ["LANGSMITH_TRACING"] = "false"
        return False
    if not settings.langsmith_api_key or not settings.langsmith_api_key.get_secret_value():
        log.warning("tracing.disabled", extra={"reason": "LANGSMITH_TRACING=true but LANGSMITH_API_KEY is empty"})
        os.environ["LANGSMITH_TRACING"] = "false"
        return False
    os.environ["LANGSMITH_TRACING"] = "true"
    os.environ["LANGSMITH_API_KEY"] = settings.langsmith_api_key.get_secret_value()
    os.environ["LANGSMITH_PROJECT"] = settings.langsmith_project
    os.environ["LANGSMITH_ENDPOINT"] = settings.langsmith_endpoint
    _enabled = True
    log.info("tracing.enabled", extra={"project": settings.langsmith_project, "endpoint": settings.langsmith_endpoint})
    return True


def configure_langfuse(settings: Settings) -> bool:
    """Langfuse reads LANGFUSE_* env vars; export them from settings. Returns True if on."""
    global _langfuse
    _langfuse = False
    if not settings.langfuse_tracing:
        return False
    secret = settings.langfuse_secret_key.get_secret_value() if settings.langfuse_secret_key else ""
    if not settings.langfuse_public_key or not secret:
        log.warning("tracing.disabled", extra={"reason": "LANGFUSE_TRACING=true but LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY are empty"})
        return False
    os.environ["LANGFUSE_PUBLIC_KEY"] = settings.langfuse_public_key
    os.environ["LANGFUSE_SECRET_KEY"] = secret
    os.environ["LANGFUSE_HOST"] = settings.langfuse_host
    os.environ["LANGFUSE_TRACING_ENABLED"] = "true"
    _langfuse = True
    log.info("tracing.enabled", extra={"backend": "langfuse", "host": settings.langfuse_host})
    return True


def tracing_enabled() -> bool:
    return _enabled or _langfuse


def langfuse_enabled() -> bool:
    return _langfuse


def openai_client_class():  # noqa: ANN201
    """AsyncOpenAI, or Langfuse's traced drop-in when Langfuse is on (same constructor)."""
    if _langfuse:
        from langfuse.openai import AsyncOpenAI
    else:
        from openai import AsyncOpenAI
    return AsyncOpenAI


def shutdown_tracing() -> None:
    if _langfuse:
        from langfuse import get_client

        get_client().flush()


def wrap_llm_client[T](client: T) -> T:
    if not _enabled:
        return client
    from langsmith.wrappers import wrap_openai

    return wrap_openai(client)


async def traced_case[T](case_id: str, attempt: int, fn: Callable[[], Awaitable[T]]) -> T:
    """Run one case as a single parent trace; inputs are IDs only."""
    if _langfuse:
        from langfuse import get_client

        with get_client().start_as_current_observation(name="process_case", as_type="chain", metadata={"case_id": case_id, "attempt": attempt}):
            return await _langsmith_case(case_id, attempt, fn)
    return await _langsmith_case(case_id, attempt, fn)


async def _langsmith_case[T](case_id: str, attempt: int, fn: Callable[[], Awaitable[T]]) -> T:
    if not _enabled:
        return await fn()
    from langsmith import traceable

    @traceable(name="process_case", run_type="chain", metadata={"case_id": case_id, "attempt": attempt})
    async def _run(case_id: str, attempt: int) -> Any:
        return await fn()

    return await _run(case_id, attempt)
