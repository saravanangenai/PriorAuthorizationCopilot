"""AUTH_MODE=jwt: login, cookie session, roles, CSRF header, rate limit, user CLI."""

import pathlib
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.bff.main import create_app
from app.config import Settings
from app.login import UserStore, issue_token, read_token

SECRET = "x" * 40
XRW = {"X-Requested-With": "XMLHttpRequest"}


@pytest.fixture
def jwt_app():
    data = pathlib.Path(tempfile.mkdtemp())
    store = UserStore(data / "users.json")
    store.upsert("nurse1", "correct horse battery", ["PA.Nurse"], "Nora Nurse")
    store.upsert("intake1", "another long password", ["PA.Intake"], None)
    s = Settings(environment="local", auth_mode="jwt", jwt_secret=SecretStr(SECRET), cookie_secure=False, local_data_dir=data, llm_provider="mock", docintel_provider="local", log_level="WARNING")
    with TestClient(create_app(s)) as c:
        yield c, store


def login(c, user, pw):
    return c.post("/api/auth/login", json={"username": user, "password": pw}, headers=XRW)


def test_config_is_public_and_me_needs_login(jwt_app):
    c, _ = jwt_app
    assert c.get("/api/auth/config").json() == {"mode": "jwt"}
    assert c.get("/api/me").status_code == 401


def test_login_sets_httponly_strict_cookie_and_roles(jwt_app):
    c, _ = jwt_app
    r = login(c, "nurse1", "correct horse battery")
    assert r.status_code == 200 and r.json()["roles"] == ["PA.Nurse"]
    cookie = r.headers["set-cookie"].lower()
    assert "pa_session=" in cookie and "httponly" in cookie and "samesite=strict" in cookie
    assert c.get("/api/me").json()["name"] == "Nora Nurse"
    assert c.get("/api/metrics").status_code == 403  # nurse is not admin


def test_wrong_password_and_unknown_user_look_the_same(jwt_app):
    c, _ = jwt_app
    assert login(c, "nurse1", "wrong").status_code == 401
    assert login(c, "nobody", "wrong").json() == login(c, "nurse1", "wrong").json()


def test_rate_limit_after_five_failures(jwt_app):
    c, _ = jwt_app
    for _ in range(5):
        assert login(c, "intake1", "bad").status_code == 401
    assert login(c, "intake1", "another long password").status_code == 429  # even the right one, for now


def test_post_without_x_requested_with_is_rejected(jwt_app):
    c, _ = jwt_app
    login(c, "intake1", "another long password")
    r = c.post("/api/cases", files={"file": ("a.txt", b"hello", "text/plain")})  # no header
    assert r.status_code == 403


def test_removed_user_loses_access_immediately(jwt_app):
    c, store = jwt_app
    login(c, "nurse1", "correct horse battery")
    assert c.get("/api/me").status_code == 200
    store.remove("nurse1")
    assert c.get("/api/me").status_code == 401


def test_logout_clears_cookie(jwt_app):
    c, _ = jwt_app
    login(c, "nurse1", "correct horse battery")
    c.post("/api/auth/logout", headers=XRW)
    assert c.get("/api/me").status_code == 401


def test_tokens_are_signed_and_expire():
    from app.login import Account

    acc = Account("u", "U", frozenset({"PA.Nurse"}))
    assert read_token(issue_token(acc, SECRET, 5), SECRET) == "u"
    assert read_token(issue_token(acc, SECRET, 5), "y" * 40) is None  # wrong key
    assert read_token(issue_token(acc, SECRET, -1), SECRET) is None  # expired


def test_jwt_mode_refuses_to_start_without_a_strong_secret():
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        create_app(Settings(auth_mode="jwt", jwt_secret=SecretStr("short")))


def test_users_file_hashes_passwords():
    path = pathlib.Path(tempfile.mkdtemp()) / "users.json"
    UserStore(path).upsert("a", "a very long password", ["PA.Admin"], None)
    text = path.read_text()
    assert "a very long password" not in text and "$argon2id$" in text
    if sys.platform != "win32":  # Windows doesn't support POSIX permission bits
        assert oct(path.stat().st_mode & 0o777) == "0o600"
