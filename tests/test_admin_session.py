"""Admin sessions: login, server-side expiry, and the PIN generator behind them."""
from datetime import timedelta

import pytest

import config
import security
from config import get_current_time
from conftest import log_in_admin


@pytest.fixture
def client():
    import app as app_module
    with app_module.app.test_client() as c:
        yield c


PASSWORD = {"password": "testpass-0123"}


@pytest.fixture
def clock(monkeypatch):
    """Moves the time admin logins are measured by: clock(minutes) steps it forward."""
    offset = timedelta(0)
    monkeypatch.setattr(security, "get_current_time", lambda: get_current_time() + offset)

    def step(minutes: float) -> None:
        nonlocal offset
        offset += timedelta(minutes=minutes)
    return step


def _allowed(client) -> bool:
    return client.get("/admin/users").status_code == 200


def test_a_login_lasts_15_minutes_however_busy(client, clock):
    assert client.post("/admin/auth", json=PASSWORD).status_code == 200
    assert 890 < client.get("/admin/check-auth").get_json()["seconds_left"] <= 900
    clock(14)
    assert _allowed(client)
    clock(2)  # the visit above did not extend it
    assert not _allowed(client)
    assert client.get("/admin/check-auth").get_json() == {"authenticated": False, "seconds_left": 0}
    assert b'id="loginForm"' in client.get("/admin").data


def test_the_browser_forgets_the_login_when_it_closes(client):
    r = client.post("/admin/auth", json={**PASSWORD, "remember_me": True})
    assert "expires" not in r.headers["Set-Cookie"].lower() and "max-age" not in r.headers["Set-Cookie"].lower()


def test_logging_out_ends_every_copy_of_the_cookie(client):
    client.post("/admin/auth", json=PASSWORD)
    stolen = client.get_cookie("session").value
    assert client.post("/admin/logout").status_code == 200
    client.set_cookie("session", stolen)
    assert not _allowed(client)


def test_a_restart_ends_every_login(client, monkeypatch):
    import app as app_module
    client.post("/admin/auth", json=PASSWORD)
    monkeypatch.setattr(app_module, "admin_sessions", security.AdminSessions())
    assert not _allowed(client)


def test_a_cookie_from_an_older_version_is_no_login(client):
    with client.session_transaction() as s:
        s["admin_authenticated"] = True
        s["admin_login_time"] = get_current_time().isoformat()
    assert not _allowed(client)


def test_a_non_ascii_admin_password_works(client, monkeypatch):
    monkeypatch.setattr(config, "admin_password", "türschloß-2026")
    assert client.post("/admin/auth", json={"password": "türschloß-2026"}).status_code == 200
    assert client.post("/admin/auth", json={"password": "türschloss-2026"}).status_code == 403


def test_a_hashed_admin_password_logs_in(client, monkeypatch):
    import pins
    monkeypatch.setattr(config, "admin_password", pins.hash_password("a-long-admin-password"))
    assert client.post("/admin/auth", json={"password": "a-long-admin-password"}).status_code == 200
    assert client.post("/admin/auth", json={"password": "a-long-admin-passwore"}).status_code == 403


def test_a_non_string_password_is_just_wrong(client):
    assert client.post("/admin/auth", json={"password": ["testpass-0123"]}).status_code == 403


def test_generate_pin_requires_admin(client):
    assert client.get("/admin/generate-pin").status_code == 401


def test_generate_pin_returns_an_unused_pin(client):
    import app as app_module
    from pins import is_valid_pin, trivial_pins

    app_module.users_store.create_user("alice", "482915", doors=["door"])
    log_in_admin(client)
    for length in range(4, 9):
        r = client.get(f"/admin/generate-pin?length={length}")
        pin = r.get_json()["pin"]
        assert r.status_code == 200 and is_valid_pin(pin) and len(pin) == length
        assert pin != "482915" and pin not in trivial_pins(length)
    assert len(client.get("/admin/generate-pin").get_json()["pin"]) == 6  # the default


@pytest.mark.parametrize("length", ["3", "9", "six", ""])
def test_generate_pin_rejects_bad_lengths(client, length):
    log_in_admin(client)
    r = client.get(f"/admin/generate-pin?length={length}")
    assert r.status_code == 400
    assert r.get_json()["status"] == "error"


def test_generate_pin_reports_a_full_space(client, monkeypatch):
    from users_store import UsersStore
    monkeypatch.setattr(UsersStore, "pin_taken", lambda self, pin, exclude=None: True)
    log_in_admin(client)
    assert client.get("/admin/generate-pin?length=4").status_code == 409


def test_generated_pins_avoid_disabled_users(client, monkeypatch):
    import app as app_module
    import pins
    app_module.users_store.create_user("bob", "4821", active=False, doors=["door"])
    draws = iter([4821, 5093])
    monkeypatch.setattr(pins.secrets, "randbelow", lambda _n: next(draws))
    log_in_admin(client)
    assert client.get("/admin/generate-pin?length=4").get_json()["pin"] == "5093"


# What /admin answers to anyone: the login page itself, and the login's own calls.
OPEN_TO_ALL = {"admin", "admin_auth", "admin_check_auth", "admin_logout"}


def test_every_other_admin_route_needs_the_login(client):
    # Also with Home Assistant's headers forged: they count only on the ingress listener.
    forged = {"X-Remote-User-Name": "admin", "X-Remote-User-Groups": "system-admin",
              "X-Ingress-Path": "/api/hassio_ingress/abc", "X-Forwarded-For": "172.30.32.2"}
    checked = 0
    for rule in client.application.url_map.iter_rules():
        if not rule.rule.startswith("/admin") or rule.endpoint in OPEN_TO_ALL:
            continue
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            for headers in ({}, forged):
                response = client.open(rule.rule.replace("<username>", "Rex"), method=method, headers=headers, json={})
                assert response.status_code == 401, f"{method} {rule.rule}"
                checked += 1
    assert checked >= 16


def test_the_login_page_shows_nothing_but_the_login(client):
    page = client.get("/admin").get_data(as_text=True)
    assert 'id="adminPassword"' in page
    assert "Statistics" not in page and "Audit" not in page
