"""Presidio name detection on top of the pattern rules (REDACTION_NER=presidio)."""

import pathlib
import tempfile

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("presidio_analyzer")
pytest.importorskip("en_core_web_sm")

from app.bff.main import create_app  # noqa: E402
from app.config import Settings  # noqa: E402
from app.pipeline import redaction  # noqa: E402
from tests.conftest import upload, wait_ready  # noqa: E402


@pytest.fixture(scope="module")
def presidio():
    redaction.configure_ner("presidio")
    yield
    redaction.configure_ner("none")


def test_free_text_names_are_redacted_and_restored(presidio):
    text = "Ms. Maria Delgado reports 10 weeks of back pain. Her husband John Delgado drives her to physical therapy."
    r = redaction.redact(text)
    assert "Maria Delgado" not in r.text and "John Delgado" not in r.text
    assert "10 weeks" in r.text and "physical therapy" in r.text  # clinical facts untouched
    assert r.restore(r.text) == text


def test_rules_still_run_and_headings_are_kept(presidio):
    r = redaction.redact("AUTHORIZATION REQUEST FORM\nClient Index # (CIN): 99000001X\nKOOS score 42.")
    assert "AUTHORIZATION REQUEST FORM" in r.text  # capitals heading is not a person
    assert "99000001X" not in r.text  # CIN rule
    assert "KOOS" in r.text  # clinical score is not a place (locations are not used)


EXPECTED = {
    "01_mri_complete.txt": "nurse_review_criteria_met",
    "02_mri_incomplete.txt": "nurse_review_criteria_not_met",
    "06_arf_mri.md": "nurse_review_criteria_met",
}


@pytest.mark.parametrize("sample,route", EXPECTED.items())
def test_routes_unchanged_with_presidio(sample, route):
    s = Settings(environment="local", auth_mode="dev", local_data_dir=pathlib.Path(tempfile.mkdtemp()), llm_provider="mock", docintel_provider="local", redaction_ner="presidio", log_level="WARNING")
    try:
        with TestClient(create_app(s)) as c:
            body = wait_ready(c, upload(c, sample))
        assert body["case"]["route"] == route, body["result"]["route_reasons"]
        assert body["result"]["redaction_counts"].get("PERSON", 0) >= 1
    finally:
        redaction.configure_ner("none")
