"""End to end in local mode: BFF + in-process worker, mock AI, filesystem store."""

from tests.conftest import upload, wait_ready


def test_complete_mri_request_routes_criteria_met(client):
    body = wait_ready(client, upload(client, "01_mri_complete.txt"))
    case, res = body["case"], body["result"]
    assert case["status"] == "ready" and case["route"] == "nurse_review_criteria_met"
    assert case["service_category"] == "Imaging" and case["urgency"] == "standard"
    assert res["extraction"]["cpt_codes"] == ["72148"] and res["extraction_method"] == "rules"
    assert {c["status"] for c in res["criteria"]} == {"met"}
    assert all(c["quote_verified"] and c["citation"] for c in res["criteria"])
    assert "Maria Delgado" not in res["redacted_text"] and "<PERSON_1>" in res["redacted_text"]
    assert res["letter_draft"].startswith("Re: <PERSON_1>")
    assert body["audit"]["valid"]


def test_incomplete_mri_is_not_met(client):
    res = wait_ready(client, upload(client, "02_mri_incomplete.txt"))["result"]
    status = {c["id"]: c["status"] for c in res["criteria"]}
    assert status == {"symptom_duration": "not_met", "physical_therapy": "missing", "anti_inflammatory": "met", "neuro_exam": "missing"}
    assert res["route"] == "nurse_review_criteria_not_met"


def test_wheelchair_urgent_with_scheduled_assessment_needs_info(client):
    body = wait_ready(client, upload(client, "03_wheelchair_urgent.txt"))
    case, res = body["case"], body["result"]
    assert case["urgency"] == "urgent" and case["route"] == "request_more_info"
    from datetime import datetime

    hours = (datetime.fromisoformat(case["due_by"]) - datetime.fromisoformat(case["created_at"])).total_seconds() / 3600
    assert round(hours) == 72
    assert {c["id"]: c["status"] for c in res["criteria"]}["home_assessment"] == "missing"
    assert "documentation of" in res["letter_draft"]


def test_inactive_member_goes_to_intake_staff(client):
    res = wait_ready(client, upload(client, "04_pt_inactive_member.txt"))["result"]
    assert res["route"] == "intake_staff_queue"
    assert any("inactive" in r for r in res["route_reasons"])
    assert res["extraction_method"] == "rules+llm"  # invalid NPI triggered the LLM fallback


def test_non_pa_letter_goes_to_intake_staff(client):
    res = wait_ready(client, upload(client, "05_unrelated_letter.txt"))["result"]
    assert res["route"] == "intake_staff_queue" and res["criteria"] == []


def test_review_records_override_and_phi_view(client):
    cid = upload(client, "01_mri_complete.txt")
    wait_ready(client, cid)
    revealed = client.get(f"/api/cases/{cid}?reveal=true").json()
    assert "Maria Delgado" in revealed["result"]["redacted_text"] and revealed["phi_revealed"]
    r = client.post(f"/api/cases/{cid}/review", json={"action": "request_info", "reason": "Need PT discharge note"})
    assert r.status_code == 200 and r.json()["status"] == "decided"
    assert client.post(f"/api/cases/{cid}/review", json={"action": "approve", "reason": "second try"}).status_code == 409
    audit = client.get(f"/api/cases/{cid}/audit").json()
    actions = [e["action"] for e in audit["events"]]
    assert actions == ["case.received", "case.ready", "case.phi_viewed", "case.reviewed"] and audit["verify"]["valid"]
    assert audit["events"][-1]["details"]["override"] is True
    assert client.get("/api/metrics").json()["override_rate"] == 1.0


def test_queue_orders_ready_cases_by_due_date(client):
    std = upload(client, "01_mri_complete.txt")
    urg = upload(client, "03_wheelchair_urgent.txt")
    wait_ready(client, std), wait_ready(client, urg)
    ids = [c["id"] for c in client.get("/api/cases?status=ready").json()]
    assert ids.index(urg) < ids.index(std)


def test_upload_validation(client):
    assert client.post("/api/cases", files={"file": ("x.exe", b"MZ", "application/octet-stream")}).status_code == 415
    assert client.post("/api/cases", files={"file": ("x.pdf", b"not a pdf", "application/pdf")}).status_code == 400


def test_spa_and_unknown_api(client):
    assert client.get("/api/nope").status_code == 404
    assert client.get("/api/health").json() == {"status": "ok"}
