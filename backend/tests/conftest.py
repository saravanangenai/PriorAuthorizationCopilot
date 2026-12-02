import base64
import json
import time

import pytest
from fastapi.testclient import TestClient

from app.bff.main import create_app
from app.config import Settings

SAMPLES = "samples"


@pytest.fixture()
def settings(tmp_path):
    return Settings(environment="local", auth_mode="dev", local_data_dir=tmp_path / "data", llm_provider="mock", docintel_provider="local", log_level="WARNING")


@pytest.fixture()
def client(settings):
    with TestClient(create_app(settings)) as c:
        yield c


def upload(client, name: str) -> str:
    with open(f"{SAMPLES}/{name}", "rb") as fh:
        r = client.post("/api/cases", files={"file": (name, fh, "text/plain")})
    assert r.status_code == 202, r.text
    return r.json()["id"]


def wait_ready(client, case_id: str, timeout: float = 10) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        body = client.get(f"/api/cases/{case_id}").json()
        if body["case"]["status"] in ("ready", "failed", "decided"):
            return body
        time.sleep(0.1)
    raise AssertionError(f"case {case_id} not processed: {body['case']['status']}")


def principal(name: str, roles: list[str]) -> str:
    claims = [{"typ": "preferred_username", "val": name}, {"typ": "oid", "val": "oid-" + name}] + [{"typ": "roles", "val": r} for r in roles]
    return base64.b64encode(json.dumps({"auth_typ": "aad", "claims": claims}).encode()).decode()
