"""Pytest configuration and fixtures for DoorOpener tests.

Creates a temporary options.json BEFORE any app imports so that config.py
(and hence app.py) loads test values.
"""
import json
import os
import sys
import tempfile

import pytest

# Add dooropener/ package directory to path (app source lives there)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dooropener")))

# ---------------------------------------------------------------------------
# Build temp options.json and set env vars BEFORE any app/config imports
# ---------------------------------------------------------------------------
TEST_OPTIONS = {
    "ha_url": "http://test-ha:8123",
    "ha_token": "test-token",
    "doors": [{"id": "door", "name": "Door", "entity_id": "switch.test_door",
               "battery_entity": "sensor.test_door_battery"}],
    "port": 6532,
    "test_mode": True,
    "admin_password": "testpass-0123",
    "max_attempts": 5,
    "block_time_minutes": 5,
    "max_global_attempts_per_hour": 50,
    "session_max_attempts": 3,
    "secret_key": "test-secret-key-fixed",
    "ha_cert_pem": "",
}

_tmp_dir = tempfile.mkdtemp(prefix="dooropener_test_")
_opts_path = os.path.join(_tmp_dir, "options.json")
with open(_opts_path, "w") as _f:
    json.dump(TEST_OPTIONS, _f)

os.environ["DOOROPENER_OPTIONS_PATH"] = _opts_path
os.environ["DOOROPENER_LOG_DIR"] = os.path.join(_tmp_dir, "logs")
os.environ["USERS_STORE_PATH"] = os.path.join(_tmp_dir, "users.json")


def log_in_admin(client) -> None:
    """Give *client* a fresh admin login, without the password check."""
    import app as app_module
    with client.session_transaction() as s:
        s["admin"] = app_module.admin_sessions.start()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def client():
    """Flask test client."""
    import app as app_module

    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        with app_module.app.app_context():
            yield c


@pytest.fixture(autouse=True)
def reset_state(monkeypatch):
    """Fresh rate limits, an empty users store and no CSRF check for every test."""
    import app as app_module
    import pins
    from passes import Passes
    from security import AdminSessions, RateLimiter

    # A cheap PIN hash keeps the suite fast; test_pins checks the real cost.
    monkeypatch.setitem(pins._SCRYPT, "n", 2**4)
    monkeypatch.setattr(app_module, "rate_limiter", RateLimiter())
    monkeypatch.setattr(app_module, "admin_sessions", AdminSessions())
    monkeypatch.setattr(app_module, "passes", Passes())
    monkeypatch.setattr(app_module.audit_log, "_repeats", {})
    # Dedicated CSRF tests switch it back on.
    monkeypatch.setitem(app_module.app.config, "CSRF_ENABLED", False)
    # Reset users_store to empty (tests add users as needed)
    app_module.users_store.data = {"users": {}}
    app_module.users_store._loaded = True
    app_module.users_store._index = None
    app_module.users_store._touch_dirty = False
    app_module.users_store._last_touch_flush = 0.0
    # Reset the battery cache
    app_module.ha_client._batteries = {}
