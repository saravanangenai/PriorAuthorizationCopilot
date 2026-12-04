"""Azure OpenAI and Azure AI Document Intelligence, called with managed identity.

Mock/local implementations keep the app runnable and testable offline. They
are deterministic stand-ins, not a measure of model quality.
"""

from __future__ import annotations

import asyncio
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


class _OpenAIChatLLM(LLM):
    """Chat (JSON mode) + embeddings over any OpenAI-compatible endpoint."""

    name = "openai_compatible"

    def __init__(self, client, chat: str, embedding: str, reasoning_effort: str | None, temperature: float | None, embed_client=None, local_embeddings: bool = False) -> None:  # noqa: ANN001
        from app.platform.tracing import wrap_llm_client

        # Wrapped for LangSmith only when tracing is configured; otherwise unchanged.
        self._client = wrap_llm_client(client)
        self._embed_client = wrap_llm_client(embed_client) if embed_client is not None else self._client
        self._local_embeddings = local_embeddings
        self._chat, self._embedding = chat, embedding
        # Reasoning models (gpt-5 family) take reasoning_effort and reject temperature;
        # older chat models take temperature. Only send what is configured.
        self._extra: dict = {}
        if reasoning_effort:
            self._extra["reasoning_effort"] = reasoning_effort
        if temperature is not None:
            self._extra["temperature"] = temperature

    async def json(self, system: str, user: str, *, task: str) -> LLMResult:
        from openai import BadRequestError

        start = time.perf_counter()
        for attempt in (1, 2):
            try:
                resp = await self._client.chat.completions.create(
                    model=self._chat,
                    messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                    response_format={"type": "json_object"},
                    **self._extra,
                )
                break
            except BadRequestError as exc:
                # Groq rejects a reply that isn't valid JSON (json_validate_failed): try once more.
                if attempt == 2 or (getattr(exc, "code", None) != "json_validate_failed" and "json_validate_failed" not in str(exc)):
                    raise
        text = resp.choices[0].message.content or "{}"
        return LLMResult(
            data=json.loads(text),
            model=resp.model or self._chat,
            latency_ms=int((time.perf_counter() - start) * 1000),
            prompt_tokens=resp.usage.prompt_tokens if resp.usage else 0,
            completion_tokens=resp.usage.completion_tokens if resp.usage else 0,
        )

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if self._local_embeddings:
            return [hashing_embed(t) for t in texts]
        out: list[list[float]] = []
        for i in range(0, len(texts), 64):
            resp = await self._embed_client.embeddings.create(model=self._embedding, input=texts[i : i + 64])
            out.extend(d.embedding for d in resp.data)
        return out


class AzureOpenAILLM(_OpenAIChatLLM):
    """Azure OpenAI through the GA v1 API (/openai/v1/), so no dated
    api-version to maintain. Entra ID token via managed identity."""

    name = "azure_openai"

    def __init__(self, endpoint: str, chat: str, embedding: str, reasoning_effort: str | None, temperature: float | None) -> None:
        from azure.identity.aio import get_bearer_token_provider

        from app.platform.azure_clients import credential
        from app.platform.tracing import openai_client_class

        AsyncOpenAI = openai_client_class()  # noqa: N806  (Langfuse-traced class when enabled)

        token_provider = get_bearer_token_provider(credential(), "https://ai.azure.com/.default")
        client = AsyncOpenAI(base_url=endpoint.rstrip("/") + "/openai/v1/", api_key=token_provider, max_retries=4, timeout=90)
        super().__init__(client, chat, embedding, reasoning_effort, temperature)


class OpenAIDirectLLM(_OpenAIChatLLM):
    """OpenAI API (api.openai.com) with an API key from the environment
    (on Cloud Run: a Secret Manager secret exposed as OPENAI_API_KEY).
    Not covered by a Microsoft or Google BAA: synthetic data only, unless
    OpenAI has signed a BAA with zero data retention for your organization."""

    name = "openai"

    def __init__(self, api_key: str, base_url: str | None, chat: str, embedding: str, reasoning_effort: str | None, temperature: float | None) -> None:
        from app.platform.tracing import openai_client_class

        client = openai_client_class()(api_key=api_key, base_url=base_url or None, max_retries=4, timeout=90)
        super().__init__(client, chat, embedding, reasoning_effort, temperature)


class GroqLLM(_OpenAIChatLLM):
    """Chat on Groq through its OpenAI-compatible API. Groq has no embeddings
    endpoint: embeddings go to OpenAI when an OpenAI key is set, otherwise to
    local hashed vectors (no model, no memory cost). Not covered by a Microsoft
    or Google BAA: synthetic data only."""

    name = "groq"

    def __init__(self, api_key: str, base_url: str, chat: str, reasoning_effort: str | None, temperature: float | None, openai_api_key: str | None, embedding: str) -> None:
        from app.platform.tracing import openai_client_class

        cls = openai_client_class()
        client = cls(api_key=api_key, base_url=base_url, max_retries=4, timeout=90)
        embed_client = cls(api_key=openai_api_key, max_retries=4, timeout=90) if openai_api_key else None
        super().__init__(client, chat, embedding, reasoning_effort, temperature, embed_client=embed_client, local_embeddings=embed_client is None)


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
    if settings.llm_provider == "openai":
        key = settings.openai_api_key.get_secret_value() if settings.openai_api_key else ""
        if not key:
            raise RuntimeError("OPENAI_API_KEY is not set")
        return OpenAIDirectLLM(key, settings.openai_base_url, settings.chat_deployment, settings.embedding_deployment, settings.reasoning_effort, settings.llm_temperature)
    if settings.llm_provider == "groq":
        gkey = settings.groq_api_key.get_secret_value() if settings.groq_api_key else ""
        if not gkey:
            raise RuntimeError("GROQ_API_KEY is not set")
        okey = settings.openai_api_key.get_secret_value() if settings.openai_api_key else None
        return GroqLLM(gkey, settings.groq_base_url, settings.chat_deployment, settings.reasoning_effort, settings.llm_temperature, okey or None, settings.embedding_deployment)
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
    """No cloud document service needed (used on Cloud Run and for local runs).

    - Text and markdown files: read as-is.
    - Digital PDFs: pdfplumber text, with tables written as markdown pipe tables
      (the same shape Document Intelligence returns), so the ARF procedures
      table parses the same way locally and in Azure.
    - Scanned pages (no text layer): Tesseract OCR, one page at a time at
      OCR_DPI. OCR returns plain text, so tables in scans lose their columns.
    """

    def __init__(self, ocr_enabled: bool = True, ocr_dpi: int = 200, ocr_lang: str = "eng", ocr_psm: int = 6) -> None:
        self.ocr_enabled, self.ocr_dpi, self.ocr_lang, self.ocr_psm = ocr_enabled, ocr_dpi, ocr_lang, ocr_psm

    async def read(self, data: bytes, content_type: str, filename: str) -> ParsedDocument:
        name = filename.lower()
        if name.endswith((".txt", ".md")) or content_type.startswith("text/"):
            return ParsedDocument(data.decode("utf-8", "replace"), 1, None, "local-text")
        if name.endswith(".pdf") or content_type == "application/pdf":
            # CPU-bound and blocking: keep it off the event loop so the UI stays responsive.
            return await asyncio.to_thread(self._read_pdf, data)
        if name.endswith((".png", ".jpg", ".jpeg", ".tif", ".tiff")) or content_type.startswith("image/"):
            if not self.ocr_enabled:
                raise UnsupportedDocument("Image uploads need OCR; set OCR_ENABLED=true")
            return await asyncio.to_thread(self._read_image, data)
        raise UnsupportedDocument(f"Unsupported file type for local mode: {filename}")

    def _read_image(self, data: bytes) -> ParsedDocument:
        """PNG/JPEG, or multi-page TIFF (typical for faxes): OCR each frame."""
        from PIL import Image, ImageSequence

        pages, confs = [], []
        with Image.open(io.BytesIO(data)) as img:
            for frame in ImageSequence.Iterator(img):
                text, conf = self._ocr_image(frame.convert("L"))
                pages.append(text)
                if conf is not None:
                    confs.append(conf)
        full = "\n<!-- PageBreak -->\n".join(pages)
        if not full.strip():
            raise UnsupportedDocument("OCR found no text in the image")
        return ParsedDocument(full, len(pages), round(sum(confs) / len(confs), 3) if confs else None, "local-tesseract")

    def _read_pdf(self, data: bytes) -> ParsedDocument:
        import pdfplumber

        pages: list[str] = []
        ocr_conf: list[float] = []
        ocr_pages: list[int] = []
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            for i, page in enumerate(pdf.pages):
                text = _page_text_with_tables(page)
                if not text.strip() and self.ocr_enabled:
                    text, conf = self._ocr_page(data, i)
                    ocr_pages.append(i + 1)
                    if conf is not None:
                        ocr_conf.append(conf)
                pages.append(text)
                page.close()  # pdfplumber caches layout objects per page; free them
            n = len(pdf.pages)
        full = "\n<!-- PageBreak -->\n".join(pages)
        if not full.strip():
            raise UnsupportedDocument("PDF has no readable text (scanned, and OCR is off or found nothing)")
        model = "local-pdfplumber+tesseract" if ocr_pages else "local-pdfplumber"
        conf = round(sum(ocr_conf) / len(ocr_conf), 3) if ocr_conf else None
        return ParsedDocument(full, n, conf, model)

    def _ocr_page(self, data: bytes, index: int) -> tuple[str, float | None]:
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(data)
        try:
            image = pdf[index].render(scale=self.ocr_dpi / 72, grayscale=True).to_pil()
        finally:
            pdf.close()
        try:
            return self._ocr_image(image)
        finally:
            image.close()

    def _ocr_image(self, image) -> tuple[str, float | None]:  # noqa: ANN001  (PIL.Image)
        import pytesseract

        try:
            d = pytesseract.image_to_data(image, lang=self.ocr_lang, config=f"--psm {self.ocr_psm}", output_type=pytesseract.Output.DICT)
        except pytesseract.TesseractNotFoundError as exc:
            raise UnsupportedDocument("Scanned pages need OCR, but Tesseract is not installed") from exc
        lines: dict[tuple[int, int, int], list[str]] = {}
        confs: list[float] = []
        for word, conf, block, par, line in zip(d["text"], d["conf"], d["block_num"], d["par_num"], d["line_num"], strict=False):
            if word.strip():
                lines.setdefault((block, par, line), []).append(word)
                if float(conf) >= 0:
                    confs.append(float(conf) / 100)
        text = "\n".join(" ".join(words) for _, words in sorted(lines.items()))
        return text, (sum(confs) / len(confs) if confs else None)


def _page_text_with_tables(page) -> str:  # noqa: ANN001  (pdfplumber.page.Page)
    """Page text outside tables, then each table as a markdown pipe table."""
    tables = page.find_tables()
    if not tables:
        return page.extract_text() or ""
    outside = page
    for t in tables:
        outside = outside.outside_bbox(t.bbox)
    parts = [outside.extract_text() or ""]
    for t in tables:
        rows = [[" ".join((c or "").split()) for c in row] for row in t.extract() if any(row)]
        if rows:
            width = max(len(r) for r in rows)
            rows = [r + [""] * (width - len(r)) for r in rows]
            parts.append("\n".join(["| " + " | ".join(rows[0]) + " |", "|" + " --- |" * width] + ["| " + " | ".join(r) + " |" for r in rows[1:]]))
    return "\n\n".join(p for p in parts if p.strip())


def build_reader(settings: Settings) -> DocReader:
    if settings.docintel_provider == "azure":
        if not settings.docintel_endpoint:
            raise RuntimeError("DOCINTEL_ENDPOINT is not set")
        return AzureDocIntel(settings.docintel_endpoint)
    return LocalReader(settings.ocr_enabled, settings.ocr_dpi, settings.ocr_lang, settings.ocr_psm)
