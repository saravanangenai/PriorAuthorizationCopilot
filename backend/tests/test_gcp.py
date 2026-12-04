"""GCP / Cloud Run additions: OpenAI API provider, local PDF reader, demo mode, restart recovery."""

import json
import pathlib
import tempfile
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.bff.main import create_app
from app.config import Settings
from app.models import CaseSummary, Status
from app.platform.ai import LocalReader, OpenAIDirectLLM, build_llm
from app.platform.storage import LocalStore
from tests.conftest import wait_ready


# --- OpenAI API provider ------------------------------------------------------------
async def test_openai_direct_sends_key_model_and_reasoning_effort():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = {
            "id": "x",
            "object": "chat.completion",
            "created": 0,
            "model": "gpt-5.4-mini-2026-03-17",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": '{"ok": true}'}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
        }
        return httpx.Response(200, json=body)

    from openai import AsyncOpenAI

    llm = OpenAIDirectLLM("sk-test", None, "gpt-5.4-mini", "text-embedding-3-small", "low", None)
    llm._client = AsyncOpenAI(api_key="sk-test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    res = await llm.json("system", "user", task="evidence")

    assert res.data == {"ok": True} and res.prompt_tokens == 10
    req = seen[0]
    assert req.url.path.endswith("/chat/completions")
    assert req.headers["authorization"] == "Bearer sk-test"
    payload = json.loads(req.content)
    assert payload["model"] == "gpt-5.4-mini"
    assert payload["reasoning_effort"] == "low"
    assert "temperature" not in payload  # reasoning models reject it
    assert payload["response_format"] == {"type": "json_object"}


def test_openai_provider_requires_a_key():
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        build_llm(Settings(llm_provider="openai", openai_api_key=None))
    assert build_llm(Settings(llm_provider="openai", openai_api_key=SecretStr("sk-x"))).name == "openai"


# --- Local PDF reader -----------------------------------------------------------------
async def test_digital_pdf_tables_become_markdown():
    data = pathlib.Path("samples/06_arf_mri.pdf").read_bytes()
    doc = await LocalReader(ocr_enabled=False).read(data, "application/pdf", "06_arf_mri.pdf")
    assert doc.model == "local-pdfplumber" and doc.pages == 2
    assert "| CPT/HCPCS CODE | QTY |" in doc.markdown
    assert "| 72148 | 1 |" in doc.markdown


def test_digital_arf_pdf_end_to_end_without_azure(client):
    with open("samples/06_arf_mri.pdf", "rb") as fh:
        r = client.post("/api/cases", files={"file": ("06_arf_mri.pdf", fh, "application/pdf")})
    body = wait_ready(client, r.json()["id"])
    assert body["case"]["route"] == "nurse_review_criteria_met", body["result"]["route_reasons"]
    assert body["result"]["extraction_method"] == "rules"


# --- Demo mode --------------------------------------------------------------------------
@pytest.fixture
def demo_client():
    s = Settings(environment="local", auth_mode="demo", local_data_dir=pathlib.Path(tempfile.mkdtemp()), llm_provider="mock", docintel_provider="local", log_level="WARNING")
    with TestClient(create_app(s)) as c:
        yield c


def test_demo_mode_defaults_to_all_roles(demo_client):
    me = demo_client.get("/api/me").json()
    assert me["mode"] == "demo"
    assert me["roles"] == ["PA.Admin", "PA.Intake", "PA.Nurse"]


def test_demo_role_switcher_limits_roles(demo_client):
    h = {"X-Demo-Roles": "PA.Intake"}
    assert demo_client.get("/api/me", headers=h).json()["roles"] == ["PA.Intake"]
    assert demo_client.get("/api/metrics", headers=h).status_code == 403  # admin only
    # Unknown roles are dropped, not trusted.
    assert demo_client.get("/api/me", headers={"X-Demo-Roles": "PA.Root,PA.Nurse"}).json()["roles"] == ["PA.Nurse"]


def test_demo_header_ignored_outside_demo_mode(client):
    roles = client.get("/api/me", headers={"X-Demo-Roles": "PA.Intake"}).json()["roles"]
    assert "PA.Nurse" in roles  # dev mode uses DEV_ROLES, not the header


# --- Restart recovery -------------------------------------------------------------------
async def test_unfinished_cases_are_requeued_on_startup():
    data_dir = pathlib.Path(tempfile.mkdtemp())
    store = LocalStore(data_dir)
    sample = pathlib.Path("samples/01_mri_complete.txt").read_bytes()
    case = CaseSummary(id=str(uuid.uuid4()), created_at=datetime.now(UTC), created_by="test", filename="01_mri_complete.txt")
    await store.put_blob(f"documents/{case.id}/original", sample, "text/plain")
    case.status = Status.PROCESSING  # as if the instance stopped mid-case
    await store.upsert_case(case)

    s = Settings(environment="local", auth_mode="dev", local_data_dir=data_dir, llm_provider="mock", docintel_provider="local", log_level="WARNING")
    with TestClient(create_app(s)) as c:
        body = wait_ready(c, case.id)
    assert body["case"]["status"] == "ready"


async def test_multipage_tiff_fax_is_ocrd():
    import shutil

    if not shutil.which("tesseract"):
        pytest.skip("Tesseract not installed")
    import io

    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(pathlib.Path("samples/06_arf_mri_scanned.pdf").read_bytes())
    frames = [pdf[i].render(scale=150 / 72, grayscale=True).to_pil() for i in range(len(pdf))]
    buf = io.BytesIO()
    frames[0].save(buf, format="TIFF", save_all=True, append_images=frames[1:])
    doc = await LocalReader().read(buf.getvalue(), "image/tiff", "fax.tif")
    assert doc.pages == 2 and doc.model == "local-tesseract"
    assert "AUTHORIZATION REQUEST FORM" in doc.markdown and doc.ocr_confidence > 0.8
