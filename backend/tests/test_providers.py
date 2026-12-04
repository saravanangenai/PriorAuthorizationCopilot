"""Groq chat provider and the Langfuse tracing switch."""

import json

import httpx
import pytest
from pydantic import SecretStr

from app.config import Settings
from app.platform import tracing
from app.platform.ai import GroqLLM, build_llm


def _chat_reply(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "x",
            "object": "chat.completion",
            "created": 0,
            "model": "openai/gpt-oss-120b",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        },
    )


def _groq_with(handler) -> GroqLLM:  # noqa: ANN001
    from openai import AsyncOpenAI

    llm = GroqLLM("gsk-test", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b", "low", None, None, "text-embedding-3-small")
    llm._client = AsyncOpenAI(api_key="gsk-test", base_url="https://api.groq.com/openai/v1", max_retries=0, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return llm


async def test_groq_chat_request_shape():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _chat_reply('{"findings": []}')

    res = await _groq_with(handler).json("sys", "user", task="evidence")
    assert res.data == {"findings": []}
    req = seen[0]
    assert str(req.url) == "https://api.groq.com/openai/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer gsk-test"
    body = json.loads(req.content)
    assert body["model"] == "openai/gpt-oss-120b" and body["reasoning_effort"] == "low"
    assert body["response_format"] == {"type": "json_object"}


async def test_groq_retries_once_when_reply_is_not_valid_json():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(400, json={"error": {"message": "Failed to generate JSON", "type": "invalid_request_error", "code": "json_validate_failed"}})
        return _chat_reply('{"ok": true}')

    res = await _groq_with(handler).json("sys", "user", task="evidence")
    assert res.data == {"ok": True} and calls["n"] == 2


async def test_groq_without_openai_key_uses_local_embeddings():
    llm = _groq_with(lambda r: pytest.fail("embeddings must not call Groq"))
    vecs = await llm.embed(["lumbar MRI radiculopathy", "power wheelchair"])
    assert len(vecs) == 2 and len(vecs[0]) == 256


def test_groq_provider_needs_a_key():
    with pytest.raises(RuntimeError, match="GROQ_API_KEY"):
        build_llm(Settings(llm_provider="groq", groq_api_key=None))
    assert build_llm(Settings(llm_provider="groq", groq_api_key=SecretStr("gsk-x"))).name == "groq"


# --- Langfuse ------------------------------------------------------------------------------
def test_langfuse_off_by_default_and_needs_keys():
    assert tracing.configure_langfuse(Settings()) is False
    assert tracing.configure_langfuse(Settings(langfuse_tracing=True, langfuse_public_key="pk-lf-x", langfuse_secret_key=None)) is False
    from openai import AsyncOpenAI

    assert tracing.openai_client_class() is AsyncOpenAI


async def test_langfuse_on_uses_traced_client_and_case_span(monkeypatch):
    for k in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_HOST", "LANGFUSE_TRACING_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "0")  # create spans, export none (no network in tests)
    s = Settings(langfuse_tracing=True, langfuse_public_key="pk-lf-test", langfuse_secret_key=SecretStr("sk-lf-test"), langfuse_host="http://127.0.0.1:9")
    try:
        assert tracing.configure_langfuse(s) is True
        from langfuse.openai import AsyncOpenAI as TracedAsyncOpenAI

        assert tracing.openai_client_class() is TracedAsyncOpenAI

        async def work() -> str:
            return "done"

        assert await tracing.traced_case("case-1", 1, work) == "done"
    finally:
        tracing.configure_langfuse(Settings())
