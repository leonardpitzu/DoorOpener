"""Security and rate-limiting tests."""
import json
from unittest.mock import patch, MagicMock

import pytest
from werkzeug.test import Client

from conftest import log_in_admin
from security import LocalProxyFix


@pytest.fixture
def app_module():
    import app as app_module
    return app_module


@pytest.fixture
def _client(app_module):
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        with app_module.app.app_context():
            yield c


def _std_headers():
    return {
        "User-Agent": "pytest-client/1.0 (+https://example.test) long-ua",
        "Accept-Language": "en-US,en;q=0.9",
        "Content-Type": "application/json",
    }


def test_security_headers_on_index(_client):
    resp = _client.get("/", headers={"User-Agent": "pytest", "Accept-Language": "en"})
    assert resp.status_code == 200
    for h in [
        "X-Content-Type-Options",
        "X-Frame-Options",
        "Referrer-Policy",
        "Content-Security-Policy",
    ]:
        assert h in resp.headers
    # X-XSS-Protection is intentionally not set (superseded by CSP)
    assert "X-XSS-Protection" not in resp.headers


def _block(throttle, key):
    for _ in range(throttle.limit):
        throttle.fail(key)


def _last_status(app_module):
    return app_module.audit_log.tail()[-1]["status"]


def _session_id(client):
    client.post("/open-door", data=json.dumps({}), headers=_std_headers())
    with client.session_transaction() as s:
        return s["_session_id"]


def test_open_door_session_blocked_flow(_client, app_module):
    _block(app_module.rate_limiter.pin_session, _session_id(_client))
    r = _client.post(
        "/open-door", data=json.dumps({"pin": "1234"}), headers=_std_headers()
    )
    assert r.status_code == 401
    assert r.get_json() == {"status": "error", "message": "NOT OPENED"}  # nothing says blocked
    assert _last_status(app_module) == "BLOCKED"


def test_open_door_ip_blocked_flow(_client, app_module, monkeypatch):
    monkeypatch.setattr("app.client_identity", lambda: ("9.9.9.9", "sessX"))
    _block(app_module.rate_limiter.pin_ip, "9.9.9.9")
    r = _client.post(
        "/open-door", data=json.dumps({"pin": "1234"}), headers=_std_headers()
    )
    assert r.status_code == 401
    assert r.get_json() == {"status": "error", "message": "NOT OPENED"}  # nothing says blocked
    assert _last_status(app_module) == "BLOCKED"


def test_admin_auth_blocking(_client, app_module, monkeypatch):
    import config
    wrong = {"password": "nope"}
    h = _std_headers()
    for _ in range(config.SESSION_MAX_ATTEMPTS):
        r = _client.post("/admin/auth", data=json.dumps(wrong), headers=h)
        assert r.status_code == 403
    r = _client.post("/admin/auth", data=json.dumps(wrong), headers=h)
    assert r.status_code == 429


def test_admin_auth_success(_client, app_module, monkeypatch):
    import config
    monkeypatch.setattr(config, "admin_password", "secret")
    r = _client.post(
        "/admin/auth",
        data=json.dumps({"password": "secret"}),
        headers=_std_headers(),
    )
    assert r.status_code == 200
    r2 = _client.get("/admin/check-auth")
    assert r2.status_code == 200
    data = r2.get_json()
    assert data.get("authenticated") is True


def test_testmode_pin_success(_client, app_module):
    app_module.users_store.create_user("alice", "1234", doors=["door"])
    r = _client.post(
        "/open-door", data=json.dumps({"pin": "1234"}), headers=_std_headers()
    )
    assert r.status_code == 200
    assert r.get_json()["message"] == "OPENED"


def test_admin_logout_endpoint(_client):
    log_in_admin(_client)
    r = _client.post("/admin/logout")
    assert r.status_code == 200
    r2 = _client.get("/admin/check-auth")
    assert r2.status_code == 200
    assert r2.get_json().get("authenticated") is False


def test_admin_page_renders(_client):
    r = _client.get("/admin")
    assert r.status_code == 200


def test_battery_non200_returns_none(_client, app_module):
    mock_response = MagicMock()
    mock_response.status_code = 500
    mock_response.text = "error"
    with patch.object(app_module.ha_client.session, "get", return_value=mock_response):
        response = _client.get("/battery")
        assert response.status_code == 200
        assert response.get_json()["level"] is None


def test_battery_exception_returns_none(_client, app_module):
    with patch.object(app_module.ha_client.session, "get", side_effect=Exception("boom")):
        response = _client.get("/battery")
        assert response.status_code == 200
        assert response.get_json()["level"] is None


@pytest.mark.parametrize("entity, service", [
    ("switch.test_door", "switch/turn_on"),
    ("lock.test_door", "lock/unlock"),
    ("input_boolean.open", "input_boolean/turn_on"),
    ("button.gate_open", "button/press"),
    ("cover.barrier", "cover/open_cover"),
    ("script.open_gate", "script/turn_on"),
])
def test_each_kind_of_entity_opens_with_its_own_service(_client, app_module, monkeypatch, entity, service):
    import config
    door = config.Door("door", "Door", entity)
    monkeypatch.setattr(config, "doors", (door,))
    monkeypatch.setattr(config, "_doors_by_id", {"door": door})
    monkeypatch.setattr(config, "test_mode", False)
    monkeypatch.setattr(config, "report_to_ha", False)
    app_module.users_store.create_user("alice", "1234", doors=["door"])
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.raise_for_status = lambda: None
    with patch.object(app_module.ha_client.session, "post", return_value=mock_resp) as post:
        r = _client.post(
            "/open-door", data=json.dumps({"pin": "1234"}), headers=_std_headers()
        )
        assert r.status_code == 200
        assert r.get_json()["message"] == "OPENED"
        assert post.call_args.args[0].endswith(f"/api/services/{service}")
        assert post.call_args.kwargs["json"] == {"entity_id": entity}


def test_battery_invalid_format(_client, app_module):
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"state": "unknown"}
    with patch.object(app_module.ha_client.session, "get", return_value=mock_response):
        response = _client.get("/battery")
        assert response.status_code == 200
        assert response.get_json()["level"] is None


def test_admin_logs_parsing(_client, app_module):
    app_module.audit_log.clear()
    app_module.audit_log.record("1.2.3.4", "sess", "alice", "SUCCESS", "Door opened")
    log_in_admin(_client)
    r = _client.get("/admin/logs")
    assert r.status_code == 200
    data = r.get_json()
    assert "logs" in data and isinstance(data["logs"], list)
    assert any(row.get("user") == "alice" for row in data["logs"])


def test_blocked_denies_the_correct_pin_without_saying_so(_client, app_module):
    app_module.users_store.create_user("alice", "1234", doors=["door"])
    _block(app_module.rate_limiter.pin_session, _session_id(_client))
    r = _client.post(
        "/open-door", data=json.dumps({"pin": "1234"}), headers=_std_headers()
    )
    assert r.status_code == 401
    assert r.get_json() == {"status": "error", "message": "NOT OPENED"}  # nothing says blocked
    assert _last_status(app_module) == "BLOCKED"


@pytest.mark.parametrize("pin", ["0000", "abc"])
def test_a_block_looks_like_the_wrong_pins_before_it(_client, app_module, pin):
    """Wrong or malformed: the tries before, at and after the block get one answer."""
    import config
    answers = set()
    for _ in range(config.SESSION_MAX_ATTEMPTS + 1):
        r = _client.post("/open-door", data=json.dumps({"pin": pin}), headers=_std_headers())
        answers.add((r.status_code, r.get_data()))
    assert len(answers) == 1
    assert _last_status(app_module) == "BLOCKED"


def test_admin_ip_block_across_sessions(_client, app_module, monkeypatch):
    """Same IP, rotating sessions: the per-IP admin throttle still trips."""
    counter = {"n": 0}

    def fake_identity():
        counter["n"] += 1
        return "5.5.5.5", f"sess-{counter['n']}"

    monkeypatch.setattr("app.client_identity", fake_identity)
    wrong = json.dumps({"password": "nope"})
    h = _std_headers()
    for _ in range(app_module.config.SESSION_MAX_ATTEMPTS):
        r = _client.post("/admin/auth", data=wrong, headers=h)
        assert r.status_code == 403
    r = _client.post("/admin/auth", data=wrong, headers=h)
    assert r.status_code == 429
    assert "blocked_until" in r.get_json()



# ---------------------------------------------------------------------------
# X-Forwarded-For is believed only from a proxy on the local network
# ---------------------------------------------------------------------------


def _seen_address(peer, forwarded="203.0.113.7", proto="https"):
    def echo(environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [f"{environ['REMOTE_ADDR']} {environ['wsgi.url_scheme']}".encode()]
    r = Client(LocalProxyFix(echo, hops=1)).get(
        "/", environ_base={"REMOTE_ADDR": peer},
        headers={"X-Forwarded-For": forwarded, "X-Forwarded-Proto": proto})
    return r.get_data(as_text=True).split()


@pytest.mark.parametrize("proxy", ["127.0.0.1", "172.30.33.4", "192.168.0.20", "10.1.2.3", "::1",
                                   "fd00::5", "::ffff:192.168.0.20"])
def test_a_proxy_on_the_local_network_is_believed(proxy):
    assert _seen_address(proxy) == ["203.0.113.7", "https"]


@pytest.mark.parametrize("stranger", ["8.8.8.8", "1.1.1.1", "2a00:1450:4001::1", "not-an-address"])
def test_a_client_on_the_internet_cannot_pick_its_address(stranger):
    assert _seen_address(stranger) == [stranger, "http"]


@pytest.mark.parametrize("state_code, state, opened", [
    (404, None, False),            # the entity is gone: Home Assistant skips it and answers 200
    (200, "unavailable", False),   # so it does for one that is offline
    (200, "locked", True),         # a lock may report its new state late
    (200, "on", True),             # was on already
    (500, None, True),             # the lookup failed, the call did not
])
def test_a_door_that_cannot_act_is_not_opened(_client, app_module, monkeypatch, state_code, state, opened):
    import config
    monkeypatch.setattr(config, "test_mode", False)
    monkeypatch.setattr(config, "report_to_ha", False)
    app_module.users_store.create_user("rex", "4826", doors=["door"])
    call, lookup = MagicMock(status_code=200), MagicMock(status_code=state_code)
    call.json.return_value = []
    lookup.json.return_value = {"state": state}
    with patch.object(app_module.ha_client.session, "post", return_value=call), \
            patch.object(app_module.ha_client.session, "get", return_value=lookup):
        r = _client.post("/open-door", json={"pin": "4826"}, headers=_std_headers())
    entry = app_module.audit_log.tail()[-1]
    if opened:
        assert (r.status_code, r.get_json()["message"]) == (200, "OPENED")
    else:
        assert r.status_code == 401 and r.get_json() == {"status": "error", "message": "NOT OPENED"}
        assert entry["status"] == "FAILURE" and "switch.test_door" in entry["details"]
