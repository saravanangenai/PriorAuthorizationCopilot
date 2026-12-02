"""Optional LangSmith tracing.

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
_enabled = False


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


def tracing_enabled() -> bool:
    return _enabled


def wrap_llm_client[T](client: T) -> T:
    if not _enabled:
        return client
    from langsmith.wrappers import wrap_openai

    return wrap_openai(client)


async def traced_case[T](case_id: str, attempt: int, fn: Callable[[], Awaitable[T]]) -> T:
    """Run one case as a single parent trace; inputs are IDs only."""
    if not _enabled:
        return await fn()
    from langsmith import traceable

    @traceable(name="process_case", run_type="chain", metadata={"case_id": case_id, "attempt": attempt})
    async def _run(case_id: str, attempt: int) -> Any:
        return await fn()

    return await _run(case_id, attempt)
