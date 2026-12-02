"""Azure OpenAI and Azure AI Document Intelligence, called with managed identity.

Mock/local implementations keep the app runnable and testable offline. They
are deterministic stand-ins, not a measure of model quality.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.config import Settings


# ============================================================ LLM ==== #
@dataclass
class LLMResult:
    data: dict
    model: str
    latency_ms: int
    prompt_tokens: int = 0
    completion_tokens: int = 0


class LLM(ABC):
    name = "base"

    @abstractmethod
    async def json(self, system: str, user: str, *, task: str) -> LLMResult: ...

    @abstractmethod
    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class AzureOpenAILLM(LLM):
    """Azure OpenAI through the GA v1 API (/openai/v1/), so no dated
    api-version to maintain. Entra ID token via managed identity."""

    name = "azure_openai"

    def __init__(self, endpoint: str, chat: str, embedding: str, reasoning_effort: str | None, temperature: float | None) -> None:
        from azure.identity.aio import get_bearer_token_provider
        from openai import AsyncOpenAI

        from app.platform.azure_clients import credential

        token_provider = get_bearer_token_provider(credential(), "https://ai.azure.com/.default")
        from app.platform.tracing import wrap_llm_client

        # Wrapped for LangSmith only when tracing is configured; otherwise unchanged.
        self._client = wrap_llm_client(AsyncOpenAI(base_url=endpoint.rstrip("/") + "/openai/v1/", api_key=token_provider, max_retries=4, timeout=90))
        self._chat, self._embedding = chat, embedding
        # Reasoning models (gpt-5 family) take reasoning_effort and reject temperature;
        # older chat models take temperature. Only send what is configured.
        self._extra: dict = {}
        if reasoning_effort:
            self._extra["reasoning_effort"] = reasoning_effort
        if temperature is not None:
            self._extra["temperature"] = temperature

    async def json(self, system: str, user: str, *, task: str) -> LLMResult:
        start = time.perf_counter()
        resp = await self._client.chat.completions.create(
            model=self._chat,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_object"},
            **self._extra,
        )
        text = resp.choices[0].message.content or "{}"
        return LLMResult(
            data=json.loads(text),
            model=resp.model or self._chat,
            latency_ms=int((time.perf_counter() - start) * 1000),
            prompt_tokens=resp.usage.prompt_tokens if resp.usage else 0,
            completion_tokens=resp.usage.completion_tokens if resp.usage else 0,
        )

    async def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), 64):
            resp = await self._client.embeddings.create(model=self._embedding, input=texts[i : i + 64])
            out.extend(d.embedding for d in resp.data)
        return out


_WORD = re.compile(r"[a-z0-9]+")


def hashing_embed(text: str, dims: int = 256) -> list[float]:
    vec = [0.0] * dims
    toks = _WORD.findall(text.lower())
    for g in toks + [f"{a}_{b}" for a, b in zip(toks, toks[1:], strict=False)]:
        h = int(hashlib.md5(g.encode(), usedforsecurity=False).hexdigest(), 16)
        vec[h % dims] += 1.0 if (h >> 8) & 1 else -1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class MockLLM(LLM):
    """Offline stand-in. Handles the two LLM tasks in the pipeline:
    intake_fallback and evidence. Uses simple text heuristics."""

    name = "mock"

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [hashing_embed(t) for t in texts]

    async def json(self, system: str, user: str, *, task: str) -> LLMResult:
        start = time.perf_counter()
        if task == "evidence":
            data = self._evidence(user)
        else:
            data = {"requested_service": None, "cpt_codes": [], "icd10_codes": [], "ordering_npi": None, "urgency": None}
        return LLMResult(data=data, model="mock-1", latency_ms=int((time.perf_counter() - start) * 1000))

    @staticmethod
    def _evidence(user: str) -> dict:
        criteria = json.loads(re.search(r"<criteria>\s*(.*?)\s*</criteria>", user, re.S).group(1))
        notes = re.search(r"<notes>\s*(.*?)\s*</notes>", user, re.S).group(1)
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", notes) if s.strip()]
        findings = []
        for c in criteria:
            hints = [h.lower() for h in c.get("hints", [])]
            hit = next((s for s in sentences if hints and all(any(w in s.lower() for w in h.split("|")) for h in hints)), None)
            value: object = None
            if hit and re.search(r"\b(scheduled|pending|planned)\b", hit, re.I):
                hit = None  # not done yet counts as missing evidence
            if hit:
                if c["type"] == "number":
                    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:weeks?|wks?)", hit, re.I)
                    value = float(m.group(1)) if m else None
                elif c["type"] == "boolean":
                    value = not re.search(r"\b(no|denies|without|not)\b", hit, re.I)
            findings.append({"id": c["id"], "value": value, "quote": hit if value is not None else None, "status": "found" if value is not None else "not_found"})
        return {"findings": findings}


def build_llm(settings: Settings) -> LLM:
    if settings.llm_provider == "azure_openai":
        if not settings.azure_openai_endpoint:
            raise RuntimeError("AZURE_OPENAI_ENDPOINT is not set")
        return AzureOpenAILLM(settings.azure_openai_endpoint, settings.chat_deployment, settings.embedding_deployment, settings.reasoning_effort, settings.llm_temperature)
    return MockLLM()


# ============================================== Document Intelligence ==== #
@dataclass
class ParsedDocument:
    markdown: str
    pages: int
    ocr_confidence: float | None
    model: str


class UnsupportedDocument(ValueError):
    pass


class DocReader(ABC):
    @abstractmethod
    async def read(self, data: bytes, content_type: str, filename: str) -> ParsedDocument: ...


class AzureDocIntel(DocReader):
    """prebuilt-layout with markdown output: text, tables and checkboxes, with
    <!-- PageBreak --> markers so citations can name pages."""

    def __init__(self, endpoint: str) -> None:
        from azure.ai.documentintelligence.aio import DocumentIntelligenceClient

        from app.platform.azure_clients import credential

        self._client = DocumentIntelligenceClient(endpoint, credential())

    async def read(self, data: bytes, content_type: str, filename: str) -> ParsedDocument:
        from azure.ai.documentintelligence.models import DocumentContentFormat

        poller = await self._client.begin_analyze_document("prebuilt-layout", body=io.BytesIO(data), output_content_format=DocumentContentFormat.MARKDOWN)
        result = await poller.result()
        words = [w for p in (result.pages or []) for w in (p.words or [])]
        conf = round(sum(w.confidence for w in words) / len(words), 3) if words else None
        return ParsedDocument(markdown=result.content or "", pages=len(result.pages or []), ocr_confidence=conf, model="prebuilt-layout")


class LocalReader(DocReader):
    """Text files and digital PDFs only (no OCR)."""

    async def read(self, data: bytes, content_type: str, filename: str) -> ParsedDocument:
        name = filename.lower()
        if name.endswith((".txt", ".md")) or content_type.startswith("text/"):
            return ParsedDocument(data.decode("utf-8", "replace"), 1, None, "local-text")
        if name.endswith(".pdf") or content_type == "application/pdf":
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            text = "\n<!-- PageBreak -->\n".join(p.extract_text() or "" for p in reader.pages)
            if not text.strip():
                raise UnsupportedDocument("Scanned PDF has no text layer; enable Azure Document Intelligence for OCR")
            return ParsedDocument(text, len(reader.pages), None, "local-pypdf")
        raise UnsupportedDocument(f"Unsupported file type for local mode: {filename}")


def build_reader(settings: Settings) -> DocReader:
    if settings.docintel_provider == "azure":
        if not settings.docintel_endpoint:
            raise RuntimeError("DOCINTEL_ENDPOINT is not set")
        return AzureDocIntel(settings.docintel_endpoint)
    return LocalReader()
