"""Keypad brute-force protection, end to end.

Each test pins down a way the protection used to be bypassable or abusable.
"""
import itertools
from unittest.mock import MagicMock, patch

import pytest

import config


@pytest.fixture
def app_module():
    import app as app_module
    app_module.users_store.create_user("alice", "1357", doors=["door"])
    app_module.users_store.create_user("bob", "2468", active=False, doors=["door"])
    return app_module


def _fresh_client(app_module):
    """A client with no cookies, like an attacker who drops them after every try."""
    return app_module.app.test_client()


def _last_status(app_module):
    entries = app_module.audit_log.tail()
    return entries[-1]["status"] if entries else None


def _try(client, pin, **headers):
    return client.post("/open-door", json={"pin": pin}, headers=headers)


def test_forged_x_forwarded_for_does_not_dodge_the_ip_block(app_module):
    # trusted_proxies defaults to 0: the header is ignored and the socket address counts.
    codes = [_try(_fresh_client(app_module), "9999", **{"X-Forwarded-For": f"10.0.{i}.1"}).status_code
             for i in range(config.MAX_ATTEMPTS + 1)]
    assert set(codes) == {401}
    assert _last_status(app_module) == "BLOCKED"


def test_rotating_headers_does_not_dodge_the_ip_block(app_module):
    agents = (f"Mozilla/5.0 build {i}" for i in itertools.count())
    codes = [_try(_fresh_client(app_module), "9999", **{"User-Agent": next(agents), "Accept-Language": "x"}).status_code
             for _ in range(config.MAX_ATTEMPTS + 1)]
    assert set(codes) == {401}
    assert _last_status(app_module) == "BLOCKED"


@pytest.mark.parametrize("agent", [
    "curl/8.5.0",
    "HomeAssistant/2026.11 aiohttp/3.11",
    "Mozilla/5.0 (Linux; Android 12; CUBOT KINGKONG 7) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36",
    "",
])
def test_any_user_agent_may_open_the_door(app_module, agent):
    assert _try(_fresh_client(app_module), "1357", **{"User-Agent": agent}).status_code == 200


def test_a_disabled_pin_is_just_a_wrong_pin(app_module):
    client = _fresh_client(app_module)
    responses = [_try(client, "2468") for _ in range(config.SESSION_MAX_ATTEMPTS)]

    assert [r.status_code for r in responses] == [401] * config.SESSION_MAX_ATTEMPTS
    assert responses[0].get_json()["message"] == _try(_fresh_client(app_module), "0000").get_json()["message"]
    assert _try(client, "2468").get_json() == responses[0].get_json()
    assert _last_status(app_module) == "BLOCKED"  # they counted
    entries = app_module.audit_log.tail()
    assert any(e["status"] == "DISABLED" and e["user"] == "bob" for e in entries)


def test_unicode_digits_are_an_invalid_format_not_a_crash(app_module):
    r = _try(_fresh_client(app_module), "١٣٥٧")  # Arabic-Indic 1357
    assert r.status_code == 401
    assert r.get_json()["message"] == "NOT OPENED"


def test_wrong_pins_do_not_reveal_how_many_tries_are_left(app_module):
    assert _try(_fresh_client(app_module), "0000").get_json() == {"status": "error", "message": "NOT OPENED"}


def test_the_global_threshold_alerts_but_never_locks_anyone_out(app_module, monkeypatch):
    monkeypatch.setattr(config, "test_mode", False)
    monkeypatch.setattr(app_module, "_in_background", lambda fn, *args: fn(*args))
    notify = MagicMock()
    monkeypatch.setattr(type(app_module.ha_client), "notify", notify)  # __slots__: patch the class
    ips = (f"10.9.{i // 250}.{i % 250}" for i in itertools.count())
    monkeypatch.setattr("app.client_identity", lambda: (next(ips), "s"))

    for _ in range(config.MAX_GLOBAL_ATTEMPTS_PER_HOUR + 5):
        app_module.rate_limiter.pin_session.reset("s")
        _try(_fresh_client(app_module), "0000")

    notify.assert_called_once()
    assert "possible brute force" in notify.call_args.args[0]
    assert [e["status"] for e in app_module.audit_log.tail()].count("GLOBAL_THRESHOLD") >= 1

    ok = MagicMock(status_code=200, raise_for_status=lambda: None)
    with patch.object(app_module.ha_client.session, "post", return_value=ok):
        assert _try(_fresh_client(app_module), "1357").status_code == 200


def test_admin_failures_count_toward_the_alert(app_module, monkeypatch):
    ips = (f"10.8.{i // 250}.{i % 250}" for i in itertools.count())
    monkeypatch.setattr("app.client_identity", lambda: (next(ips), "s"))
    alarm = app_module.rate_limiter.alarm
    for _ in range(alarm.threshold - 1):
        _fresh_client(app_module).post("/admin/auth", json={"password": "nope"})
    assert alarm.record() is True  # one more failure reaches the threshold


def test_home_assistant_failures_reach_the_audit_log(app_module, monkeypatch):
    import requests

    monkeypatch.setattr(config, "test_mode", False)
    with patch.object(app_module.ha_client.session, "post", side_effect=requests.ConnectionError("http://ha:8123 down")):
        r = _try(_fresh_client(app_module), "1357")
    assert r.status_code == 401
    entry = app_module.audit_log.tail()[-1]
    assert entry["status"] == "FAILURE" and entry["user"] == "alice"
    assert entry["details"] == "Door: Home Assistant unreachable (ConnectionError)"  # no URL leaked

    denied = MagicMock(status_code=401)
    denied.raise_for_status.side_effect = requests.HTTPError(response=denied)
    with patch.object(app_module.ha_client.session, "post", return_value=denied):
        _try(_fresh_client(app_module), "1357")
    assert app_module.audit_log.tail()[-1]["details"] == "Door: Home Assistant API error: 401"


def test_a_failed_notification_never_raises(app_module, caplog):
    import requests

    with patch.object(app_module.ha_client.session, "post", side_effect=requests.Timeout("slow")):
        app_module.ha_client.notify("title", "message")  # must not raise
    assert "Could not send Home Assistant notification" in caplog.text


def test_an_unreadable_user_store_opens_nothing_and_says_no_more(app_module, monkeypatch):
    from users_store import UsersStore, UsersStoreError

    def unreadable(self, pin, now):
        raise UsersStoreError("Cannot parse users store")

    monkeypatch.setattr(UsersStore, "authorize", unreadable)
    r = _try(_fresh_client(app_module), "1357")
    assert r.status_code == 401
    assert r.get_json() == {"status": "error", "message": "NOT OPENED"}


def _answer(response):
    """All a client can see of an answer, bar its date and the session it was given."""
    cookies = sorted(c.split("=")[0] for c in response.headers.getlist("Set-Cookie"))
    headers = {k: v for k, v in response.headers.items() if k not in ("Set-Cookie", "Date")}
    return response.status_code, response.data, headers, cookies


def test_a_right_pin_that_could_not_open_looks_like_a_wrong_one(app_module, monkeypatch):
    """Nothing public may tell that the backend failed, nor that the PIN was right."""
    import requests

    from users_store import UsersStore, UsersStoreError

    monkeypatch.setattr(config, "test_mode", False)
    wrong = _answer(_try(_fresh_client(app_module), "0000"))
    with patch.object(app_module.ha_client.session, "post", side_effect=requests.Timeout("slow")):
        assert _answer(_try(_fresh_client(app_module), "1357")) == wrong

    def broken(error):
        def authorize(self, pin, now):
            raise error
        return authorize

    monkeypatch.setitem(app_module.app.config, "PROPAGATE_EXCEPTIONS", False)
    for error in (UsersStoreError("corrupt"), RuntimeError("bug")):
        monkeypatch.setattr(UsersStore, "authorize", broken(error))
        assert _answer(_try(_fresh_client(app_module), "1357")) == wrong


def test_the_public_side_never_names_what_is_behind_it(app_module):
    client = _fresh_client(app_module)
    static = [f"/static/{name}" for name in
              ("keypad.js", "keypad.css", "admin.js", "admin.css", "service-worker.js", "manifest.webmanifest")]
    for path in ["/", "/door", "/admin", "/manifest.webmanifest", "/service-worker.js", "/health", *static]:
        body = client.get(path).get_data(as_text=True).lower()
        assert "home assistant" not in body and "test mode" not in body, path


def test_requests_while_blocked_do_not_flood_the_audit_log(app_module):
    client = _fresh_client(app_module)
    while _last_status(app_module) != "BLOCKED":
        _try(client, "0000")
    before = len(app_module.audit_log.tail())
    for _ in range(50):
        assert _try(client, "0000").status_code == 401
    assert len(app_module.audit_log.tail()) == before
