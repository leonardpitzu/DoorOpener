"""Keypad brute-force protection, end to end.

Each test pins down a way the protection used to be bypassable or abusable.
"""
import itertools
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import pytest

import config
from security import UNKNOWN_PHONES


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


def _phone_of(app_module, pin):
    """A phone that has opened a door with *pin*."""
    phone = _fresh_client(app_module)
    assert _try(phone, pin).status_code == 200
    return phone


def _block_unknown_phones(app_module):
    for _ in range(config.SESSION_MAX_ATTEMPTS):
        _try(_fresh_client(app_module), "9999")


def test_three_wrong_pins_block_every_unknown_phone_whatever_its_address(app_module, monkeypatch):
    """Dropped cookies, new addresses and new headers buy no extra guess."""
    assert config.SESSION_MAX_ATTEMPTS == 3
    for n in range(3):
        monkeypatch.setattr("app.client_identity", lambda n=n: (f"10.0.{n}.1", f"s{n}"))
        assert _try(_fresh_client(app_module), "9999", **{"User-Agent": f"build {n}"}).status_code == 401
    monkeypatch.setattr("app.client_identity", lambda: ("10.0.9.1", "s9"))
    assert _try(_fresh_client(app_module), "1357").status_code == 401  # even the right PIN
    assert _last_status(app_module) == "BLOCKED"


def test_strangers_cannot_block_a_phone_that_opened_before(app_module):
    phone = _phone_of(app_module, "1357")
    _block_unknown_phones(app_module)
    assert _try(phone, "1357").status_code == 200


def test_three_wrong_pins_block_a_users_phones_and_nobody_elses(app_module):
    app_module.users_store.create_user("carol", "8642", doors=["door"])
    alices, alices_other, carols = (_phone_of(app_module, pin) for pin in ("1357", "1357", "8642"))
    for _ in range(3):
        _try(alices, "9999")
    assert _try(alices, "1357").status_code == 401
    assert _try(alices_other, "1357").status_code == 401
    assert _try(carols, "8642").status_code == 200
    assert _try(_fresh_client(app_module), "8642").status_code == 200  # nor unknown phones


@pytest.mark.parametrize("known", [True, False])
def test_a_right_pin_does_not_buy_more_guesses(app_module, known):
    """Whoever has one PIN used to guess the others for ever, typing their own in between."""
    client = _phone_of(app_module, "1357") if known else None
    answers = [_try(client or _fresh_client(app_module), pin).status_code
               for pin in ("9999", "1357", "9998", "1357", "9997", "1357")]
    assert answers == [401, 200, 401, 200, 401, 401]


def test_the_phone_of_a_switched_off_user_is_an_unknown_one(app_module):
    phone = _phone_of(app_module, "1357")
    app_module.users_store.update_user("alice", active=False)
    for _ in range(3):
        _try(phone, "9999")
    assert app_module.rate_limiter.pins.blocked_until(UNKNOWN_PHONES)


def test_guesses_sent_at_once_are_counted_one_by_one(app_module, monkeypatch):
    """Side by side, they would all pass the block check before the first one is counted."""
    from users_store import UsersStore

    checked = []

    def slow_check(self, pin, now):
        checked.append(pin)
        time.sleep(0.02)  # as long as a real hash takes
        return None, "AUTH_FAILURE"

    monkeypatch.setattr(UsersStore, "authorize", slow_check)
    with ThreadPoolExecutor(16) as pool:
        answers = list(pool.map(lambda n: _try(_fresh_client(app_module), f"{n:04}").status_code, range(16)))
    assert answers == [401] * 16
    assert len(checked) == 3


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


@pytest.fixture
def notify(app_module, monkeypatch):
    """Home Assistant's notifications, outside test mode."""
    monkeypatch.setattr(config, "test_mode", False)
    monkeypatch.setattr(app_module, "_in_background", lambda fn, *args: fn(*args))
    mock = MagicMock()
    monkeypatch.setattr(type(app_module.ha_client), "notify", mock)  # __slots__: patch the class
    return mock


def test_the_hourly_alert_counts_tries_during_a_block_and_blocks_nobody_else(app_module, notify):
    ok = MagicMock(status_code=200, raise_for_status=lambda: None)
    with patch.object(app_module.ha_client.session, "post", return_value=ok):
        phone = _phone_of(app_module, "1357")
        for _ in range(config.MAX_GLOBAL_ATTEMPTS_PER_HOUR + 5):
            _try(_fresh_client(app_module), "0000")
        assert _try(phone, "1357").status_code == 200

    notify.assert_called_once()
    assert "possible brute force" in notify.call_args.args[0]
    assert f"{config.MAX_GLOBAL_ATTEMPTS_PER_HOUR} PINs or admin passwords refused" in notify.call_args.args[1]
    assert [e["status"] for e in app_module.audit_log.tail()].count("GLOBAL_THRESHOLD") >= 1


def test_a_patient_guesser_raises_an_alert_once_the_block_is_an_hour(app_module, notify, monkeypatch):
    """Waiting out every block stays far below the hourly threshold."""
    import security
    now = {"t": security.get_current_time()}
    for module in (security, app_module):
        monkeypatch.setattr(module, "get_current_time", lambda: now["t"])
    alerted_after = []
    for _ in range(5):  # blocks of 5, 10, 20, 40, then 80 minutes
        _block_unknown_phones(app_module)
        alerted_after.append(notify.call_count)
        now["t"] = app_module.rate_limiter.pins.blocked_until(UNKNOWN_PHONES)
    assert alerted_after == [0, 0, 0, 0, 1]
    assert "blocked for 80 minutes" in notify.call_args.args[1]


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
    after = [e["status"] for e in app_module.audit_log.tail()[before:]]
    assert after in ([], ["GLOBAL_THRESHOLD"])  # the hourly alert, once
