"""Auth flow: first-run setup, login/logout, session-guarded routes, redaction."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import load_config
from app.main import create_app


@pytest.fixture
def client(temp_config, temp_db):
    # temp_config routes JOULENAP_CONFIG/DATA_DIR at a tmp path; create_app loads it.
    app = create_app()
    with TestClient(app) as c:
        yield c


def test_secret_key_is_generated(temp_config, temp_db):
    # Example ships secret_key: CHANGE_ME; startup should replace + persist it.
    create_app()
    cfg = load_config(temp_config)
    assert cfg.app.secret_key not in ("", "CHANGE_ME")
    assert len(cfg.app.secret_key) >= 32


def test_status_reports_setup_needed(client):
    r = client.get("/api/auth/status")
    assert r.status_code == 200
    body = r.json()
    assert body["setup_needed"] is True
    assert body["authenticated"] is False


def test_me_requires_auth(client):
    assert client.get("/api/auth/me").status_code == 401


def test_setup_then_authenticated(client):
    r = client.post("/api/auth/setup", json={"username": "admin", "password": "secret12"})
    assert r.status_code == 201
    assert r.json() == {"username": "admin"}
    # Session established by setup.
    me = client.get("/api/auth/me")
    assert me.status_code == 200 and me.json()["username"] == "admin"
    # Status now reflects configured + authenticated.
    st = client.get("/api/auth/status").json()
    assert st["setup_needed"] is False and st["authenticated"] is True


def test_setup_rejected_when_account_exists(client):
    client.post("/api/auth/setup", json={"username": "admin", "password": "secret12"})
    r = client.post("/api/auth/setup", json={"username": "other", "password": "yyyyyyyy"})
    assert r.status_code == 409


def test_setup_persists_timezone(client):
    # The first-run screen sends the browser-detected timezone; it must land in app.timezone.
    r = client.post(
        "/api/auth/setup",
        json={"username": "admin", "password": "secret12", "timezone": "America/New_York"},
    )
    assert r.status_code == 201
    cfg = client.get("/api/config").json()
    assert cfg["app"]["timezone"] == "America/New_York"


def test_setup_without_timezone_keeps_default(client):
    r = client.post("/api/auth/setup", json={"username": "admin", "password": "secret12"})
    assert r.status_code == 201
    cfg = client.get("/api/config").json()
    assert cfg["app"]["timezone"] == ""


def test_setup_validation(client):
    short_user = client.post("/api/auth/setup", json={"username": "ab", "password": "secret12"})
    assert short_user.status_code == 422
    short_pass = client.post("/api/auth/setup", json={"username": "abc", "password": "no"})
    assert short_pass.status_code == 422


def test_login_logout_cycle(client):
    client.post("/api/auth/setup", json={"username": "admin", "password": "secret12"})
    client.post("/api/logout")
    assert client.get("/api/auth/me").status_code == 401

    bad = client.post("/api/login", json={"username": "admin", "password": "wrong"})
    assert bad.status_code == 401

    ok = client.post("/api/login", json={"username": "admin", "password": "secret12"})
    assert ok.status_code == 200
    assert client.get("/api/auth/me").json()["username"] == "admin"


def test_password_is_hashed_not_plaintext(client, temp_config):
    client.post("/api/auth/setup", json={"username": "admin", "password": "secret12"})
    cfg = load_config(temp_config)
    assert cfg.app.auth.password_hash.startswith("$2")
    assert "secret12" not in cfg.app.auth.password_hash


def test_setup_rejects_short_password(client):
    r = client.post("/api/auth/setup", json={"username": "admin", "password": "1234"})
    assert r.status_code == 422


# --- the password-length boundary ---------------------------------------------
#
# Eight is the documented minimum, so both sides of it need a test: a nine-character
# password proves nothing about where the line sits, and "at least 8" quietly becoming
# "more than 8" would reject the password the setup wizard itself suggests.


def test_exactly_eight_characters_is_accepted_at_setup(client):
    r = client.post("/api/auth/setup", json={"username": "admin", "password": "12345678"})
    assert r.status_code == 201


def test_seven_characters_is_refused_at_setup(client):
    r = client.post("/api/auth/setup", json={"username": "admin", "password": "1234567"})
    assert r.status_code == 422


def test_exactly_eight_characters_is_accepted_on_an_account_change(client):
    client.post("/api/auth/setup", json={"username": "admin", "password": "secret12"})

    r = client.put(
        "/api/account",
        json={"current_password": "secret12", "username": "admin", "password": "abcdefgh"},
    )

    assert r.status_code == 200
    client.post("/api/logout")
    assert client.post(
        "/api/login", json={"username": "admin", "password": "abcdefgh"}
    ).status_code == 200


def test_seven_characters_is_refused_on_an_account_change(client):
    client.post("/api/auth/setup", json={"username": "admin", "password": "secret12"})

    r = client.put(
        "/api/account",
        json={"current_password": "secret12", "username": "admin", "password": "abcdefg"},
    )

    assert r.status_code == 422


# --- concurrent account writes --------------------------------------------------
#
# The checks (no account yet / current password right) used to run outside ConfigStore.lock,
# with a ~250 ms bcrypt between them and the write: two requests could both pass and the
# later one win.


class _NoScheduler:
    def rearm(self, _config) -> None:
        pass


def _request():
    from types import SimpleNamespace

    return SimpleNamespace(session={}, client=SimpleNamespace(host="192.0.2.50"))


def _pause_in_hash_password(monkeypatch, thread_name: str):
    """Hold ``thread_name`` inside hash_password, after its check passed, until ``go``."""
    import threading

    from app.core import security

    inside, go = threading.Event(), threading.Event()
    real = security.hash_password

    def slow(password: str) -> str:
        if threading.current_thread().name == thread_name:
            inside.set()
            go.wait(5)
        return real(password)

    monkeypatch.setattr(security, "hash_password", slow)
    return inside, go


def _in_thread(name: str, fn):
    import threading

    out: dict = {}

    def run() -> None:
        try:
            out["result"] = fn()
        except Exception as exc:  # inspected by the caller
            out["error"] = exc

    t = threading.Thread(target=run, name=name)
    t.start()
    return t, out


def test_two_concurrent_setups_create_one_account(temp_config, monkeypatch):
    from fastapi import HTTPException

    from app.api.auth import SetupRequest, setup
    from app.core.config_store import ConfigStore
    from app.core.ratelimit import LoginRateLimiter
    from app.core.security import verify_password

    store = ConfigStore.load_or_create(temp_config)
    limiter = LoginRateLimiter()
    inside, go = _pause_in_hash_password(monkeypatch, "A")

    def do(user: str, pw: str):
        return lambda: setup(
            SetupRequest(username=user, password=pw), _request(), store, _NoScheduler(), limiter
        )

    a, a_out = _in_thread("A", do("first", "first-password"))
    assert inside.wait(5)
    b, b_out = _in_thread("B", do("second", "second-password"))
    b.join(5)
    go.set()
    a.join(5)

    assert "error" not in b_out
    assert isinstance(a_out.get("error"), HTTPException) and a_out["error"].status_code == 409
    auth = store.config.app.auth
    assert auth.username == "second" and verify_password("second-password", auth.password_hash)


def test_a_password_change_wins_over_a_concurrent_change_with_the_old_password(
    temp_config, monkeypatch
):
    from fastapi import HTTPException

    from app.api.auth import AccountUpdate, update_account
    from app.core import security
    from app.core.config_store import ConfigStore

    store = ConfigStore.load_or_create(temp_config)
    old_hash = security.hash_password("old-password")
    store.update(lambda c: setattr(c.app.auth, "password_hash", old_hash))
    inside, go = _pause_in_hash_password(monkeypatch, "B")

    def change(pw: str):
        body = AccountUpdate(current_password="old-password", username="admin", password=pw)
        return lambda: update_account(body, _request(), "admin", store)

    # B (a stolen session that knows the old password) has passed its check and is hashing;
    # the admin's own change lands meanwhile.
    b, b_out = _in_thread("B", change("attacker-password"))
    assert inside.wait(5)
    a, a_out = _in_thread("A", change("admin-new-password"))
    a.join(5)
    go.set()
    b.join(5)

    assert "error" not in a_out
    assert isinstance(b_out.get("error"), HTTPException) and b_out["error"].status_code == 401
    assert security.verify_password("admin-new-password", store.config.app.auth.password_hash)
