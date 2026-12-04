from fastapi.testclient import TestClient

from app.bff.main import create_app
from app.config import Settings
from app.pipeline.criteria import passes, quote_is_verified
from app.platform.storage import LocalStore
from tests.conftest import principal


def test_easy_auth_roles(tmp_path):
    s = Settings(environment="local", auth_mode="easyauth", local_data_dir=tmp_path, log_level="WARNING")
    with TestClient(create_app(s)) as c:
        assert c.get("/api/me").status_code == 401
        h = {"x-ms-client-principal": principal("intake@contoso.com", ["PA.Intake"])}
        assert c.get("/api/me", headers=h).json() == {"name": "intake@contoso.com", "roles": ["PA.Intake"], "mode": "easyauth"}
        assert c.get("/api/metrics", headers=h).status_code == 403
        assert c.post("/api/cases/x/review", headers=h, json={"action": "approve", "reason": "looks fine"}).status_code == 403


def test_poc_default_roles_for_users_without_roles(tmp_path):
    s = Settings(environment="local", auth_mode="easyauth", local_data_dir=tmp_path, poc_default_roles="PA.Nurse", log_level="WARNING")
    with TestClient(create_app(s)) as c:
        h = {"x-ms-client-principal": principal("nurse@contoso.com", [])}
        assert c.get("/api/me", headers=h).json()["roles"] == ["PA.Nurse"]


def test_rules_and_citation_check():
    assert passes(">= 6", 10) and not passes(">= 6", 5.9) and passes("== true", True) and not passes(">= 6", None)
    notes = "Failed  conservative therapy including 8 weeks\nof physical therapy."
    assert quote_is_verified("8 weeks of physical therapy", notes)
    assert not quote_is_verified("12 weeks of physical therapy", notes)


async def test_audit_chain_detects_tampering(tmp_path):
    store = LocalStore(tmp_path)
    await store.audit("c1", "a", "one")
    await store.audit("c1", "b", "two")
    assert (await store.verify_audit("c1"))["valid"]
    p = tmp_path / "audit" / "c1.jsonl"
    p.write_text(p.read_text().replace('"actor": "a"', '"actor": "z"'))
    assert (await store.verify_audit("c1")) == {"valid": False, "broken_at_seq": 1}
