"""CalOptima-specific behavior: ARF layout parsing and decision timeframes."""

from datetime import UTC, datetime, timedelta

from app.models import add_working_days, decision_due
from app.pipeline.intake_rules import RulesIntakeExtractor
from app.pipeline.redaction import redact
from app.pipeline.run import MEMBER_TOKEN
from tests.conftest import upload, wait_ready

ARF = "samples/06_arf_mri.md"


def _arf_text() -> str:
    with open(ARF, encoding="utf-8") as fh:
        return fh.read()


# --- ARF parsing ------------------------------------------------------------------
def test_arf_procedure_table_checkbox_and_referring_npi():
    red = redact(_arf_text())
    res = RulesIntakeExtractor().extract(red.text)
    assert res.doc_type == "pa_request"
    assert [(c.value, c.method, c.quantity) for c in res.cpt_codes] == [("72148", "table", 1)]
    assert res.requested_service and res.requested_service.value == "MRI lumbar spine without contrast"
    assert sorted(c.value for c in res.icd10_codes) == ["M51.26", "M54.16"]
    # Referring provider wins over the rendering provider; no "multiple_npis" flag.
    assert res.ordering_npi and res.ordering_npi.value == "1234567893"
    # The ticked ROUTINE box wins over the printed, unticked "URGENT REQUEST".
    assert res.urgency and (res.urgency.value, res.urgency.method) == ("standard", "checkbox")
    assert not res.flags and not res.needs_llm_fallback


def test_arf_phi_is_redacted_and_cin_is_the_member_id():
    red = redact(_arf_text())
    for phi in ("DELGADO, MARIA", "99000001X", "04/12/1978", "(714) 555-0142"):
        assert phi not in red.text
    m = MEMBER_TOKEN.search(red.text)
    assert m and red.mapping[m.group(1)] == "99000001X"


def test_ticked_urgent_box_is_urgent():
    text = "AUTHORIZATION REQUEST FORM\n☐ ROUTINE ☐ RETRO ☒ URGENT REQUEST\nCPT: 72148\n"
    res = RulesIntakeExtractor().extract(text)
    assert res.urgency and res.urgency.value == "urgent" and res.urgency.method == "checkbox"


def test_two_npis_without_headings_still_flagged():
    text = "Prior authorization\nNPI: 1234567893\nNPI: 1987654328\n"
    res = RulesIntakeExtractor().extract(text)
    assert res.ordering_npi is None and "multiple_npis" in res.flags


def test_arf_end_to_end_routes_criteria_met(client):
    body = wait_ready(client, upload(client, "06_arf_mri.md"))
    case, res = body["case"], body["result"]
    assert case["route"] == "nurse_review_criteria_met", res.get("route_reasons")
    assert res["extraction_method"] == "rules"
    assert res["eligibility"]["status"] == "active"
    assert {c["status"] for c in res["criteria"]} == {"met"}
    assert "DELGADO" not in res["redacted_text"]


# --- Timeframes ------------------------------------------------------------------
MONDAY = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
THURSDAY = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)


def test_working_days_skip_weekends():
    assert add_working_days(MONDAY, 5) == MONDAY + timedelta(days=7)  # next Monday
    assert add_working_days(THURSDAY, 5) == THURSDAY + timedelta(days=7)  # Thu -> next Thu


def test_routine_is_five_working_days():
    assert decision_due(THURSDAY, "standard") == THURSDAY + timedelta(days=7)


def test_routine_awaiting_info_uses_14_day_cap():
    assert decision_due(MONDAY, "standard", awaiting_info=True) == MONDAY + timedelta(days=14)


def test_routine_never_exceeds_14_days_from_request():
    late_info = MONDAY + timedelta(days=12)
    assert decision_due(MONDAY, "standard", info_received_at=late_info) == MONDAY + timedelta(days=14)


def test_urgent_is_72_hours():
    assert decision_due(MONDAY, "urgent") == MONDAY + timedelta(hours=72)
