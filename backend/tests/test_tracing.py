"""Tracing stays off without a key, and wraps the client only when on."""

import os

from pydantic import SecretStr

from app.config import Settings
from app.platform import tracing


def test_tracing_off_by_default():
    assert tracing.configure_tracing(Settings(environment="local")) is False
    assert os.environ["LANGSMITH_TRACING"] == "false"
    sentinel = object()
    assert tracing.wrap_llm_client(sentinel) is sentinel


def test_tracing_needs_a_key():
    assert tracing.configure_tracing(Settings(langsmith_tracing=True, langsmith_api_key=None)) is False


def test_tracing_on_exports_env_and_wraps(monkeypatch):
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    s = Settings(langsmith_tracing=True, langsmith_api_key=SecretStr("lsv2_pt_test"), langsmith_project="unit-test")
    try:
        assert tracing.configure_tracing(s) is True
        assert os.environ["LANGSMITH_PROJECT"] == "unit-test"
        from openai import AsyncOpenAI

        wrapped = tracing.wrap_llm_client(AsyncOpenAI(api_key="x", base_url="http://localhost/v1/"))
        assert wrapped is not None
    finally:
        tracing.configure_tracing(Settings())
        os.environ.pop("LANGSMITH_API_KEY", None)
