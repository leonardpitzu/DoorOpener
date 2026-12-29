"""Home Assistant API client.

DoorOpener needs Home Assistant for one thing, opening the doors. Everything else
here (alerts, the opening and refusal events, battery levels) is a best-effort
extra: it is skipped when no Home Assistant is configured and never raises, so an
absent or unreachable Home Assistant cannot break the keypad or the admin panel.
The events and logbook entries are also skipped when ``report_to_ha`` is off.
"""

import logging
import threading
import time

import requests
from requests.adapters import HTTPAdapter

import config

logger = logging.getLogger("dooropener")

# The service that opens a door, per entity domain. Anything else is a switch.
_OPEN_SERVICES = {
    "lock": "lock/unlock",
    "input_boolean": "input_boolean/turn_on",
    "button": "button/press",
    "cover": "cover/open_cover",
    "script": "script/turn_on",
}

# Fired on every opening, so Home Assistant automations can react to who came in.
DOOR_OPENED_EVENT = "dooropener_door_opened"
# Fired when someone's own PIN is refused (its schedule, end date, uses or door).
ACCESS_REFUSED_EVENT = "dooropener_access_refused"


class HAError(Exception):
    """A Home Assistant call failed. The message is safe to log: it never holds the URL."""


class HAClient:
    """Thin wrapper around the HA REST API.

    Configuration values (``entity_id``, ``ha_url``, etc.) are read from
    the ``config`` module at call time so that tests can monkeypatch them.
    """

    __slots__ = ("session", "_batteries", "_battery_reads", "_battery_lock")

    _BATTERY_TTL = 60  # seconds
    _STATE_TIMEOUT = 3  # seconds, for reading one entity's state

    def __init__(self):
        self.session = requests.Session()
        adapter = HTTPAdapter(pool_connections=1, pool_maxsize=4)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        self.session.verify = config.ha_ca_bundle if config.ha_ca_bundle else True
        self.session.headers.update(
            {
                "Authorization": f"Bearer {config.ha_token}",
                "Content-Type": "application/json",
            }
        )
        self._batteries: dict[str, tuple[float, int | None]] = {}  # entity -> (fetched at, level)
        self._battery_reads: set[str] = set()  # the sensors being read right now
        self._battery_lock = threading.Lock()

    @property
    def available(self) -> bool:
        """True when a Home Assistant is configured (an app always has one)."""
        return bool(config.ha_token)

    def open_door(self, door: config.Door) -> None:
        """Call the service that opens *door*. Raises :class:`HAError`."""
        if not self.available:
            raise HAError("No Home Assistant configured")
        eid = door.entity_id
        response = self._call_service(_OPEN_SERVICES.get(eid.split(".", 1)[0], "switch/turn_on"), {"entity_id": eid})
        problem = self._unreachable(eid, response)
        if problem:
            raise HAError(problem)

    def _unreachable(self, entity: str, response: requests.Response) -> str | None:
        """Why *entity* cannot have acted on a call Home Assistant accepted, or ``None``.

        Home Assistant skips a missing or unavailable entity and still answers 200, with
        the states that changed. An entity not among those is looked up. Its state not
        changing is no failure (a lock may report late, a switch may be on already), and
        neither is a lookup that fails: the call itself was accepted.
        """
        try:
            changed = response.json()
            if not isinstance(changed, list) or any(isinstance(s, dict) and s.get("entity_id") == entity
                                                    for s in changed):
                return None
            state = self.session.get(f"{config.ha_url}/api/states/{entity}", timeout=self._STATE_TIMEOUT)
            if state.status_code == 404:
                return f"{entity} does not exist in Home Assistant"
            if state.status_code == 200 and state.json().get("state") == "unavailable":
                return f"{entity} is unavailable in Home Assistant"
        except (requests.RequestException, ValueError) as exc:
            logger.warning("Could not check %s after opening it: %s", entity, type(exc).__name__)
        return None

    def notify(self, title: str, message: str) -> None:
        """Best effort: show a persistent notification in Home Assistant."""
        self._best_effort(
            "notification",
            self._call_service,
            "persistent_notification/create",
            # A fixed id replaces the previous alert instead of stacking a new one.
            {"title": title, "message": message, "notification_id": "dooropener_alert"},
        )

    def door_opened(self, user: str, door: config.Door) -> None:
        """Best effort: tell Home Assistant who opened which door, as an event and in the logbook."""
        if not config.report_to_ha:
            return
        self._best_effort("event", self._post, f"/api/events/{DOOR_OPENED_EVENT}",
                          {"user": user, "door": door.id, "door_name": door.name, "entity_id": door.entity_id})
        self._best_effort("logbook entry", self._call_service, "logbook/log",
                          {"name": door.name, "message": f"opened by {user}", "entity_id": door.entity_id})

    def access_refused(self, user: str, reason: str, doors: list[str]) -> None:
        """Best effort: tell Home Assistant a user's own PIN was refused, and why.

        *reason* is the audit status in lower case (outside_schedule, expired, ...);
        *doors* the ids the user tried, empty from the main keypad link.
        """
        if not config.report_to_ha:
            return
        self._best_effort("event", self._post, f"/api/events/{ACCESS_REFUSED_EVENT}",
                          {"user": user, "reason": reason.lower(), "doors": doors})

    def check_connection(self) -> None:
        """Log once whether Home Assistant answers, so a wrong URL or token shows up at startup."""
        if not self.available:
            logger.warning("No Home Assistant configured: the keypad works, but cannot open any door.")
            return
        try:
            resp = self.session.get(f"{config.ha_url}/api/", timeout=10)
        except requests.RequestException as exc:
            logger.warning("Home Assistant unreachable (%s)", type(exc).__name__)
            return
        if resp.status_code == 200:
            logger.info("Connected to Home Assistant")
        elif resp.status_code == 401:
            logger.warning("Home Assistant refused the access token")
        else:
            logger.warning("Home Assistant API error: %s", resp.status_code)

    def get_battery_level(self, entity: str) -> int | None:
        """A battery sensor's percentage (0-100), or ``None``. Cached for 60s per sensor.

        One request at a time reads a sensor; the others get the previous value at once.
        Keypads poll this, and a Home Assistant that hangs would otherwise tie up every
        server thread. A failed read is cached too, and keeps the previous value.
        """
        if not entity or not self.available:
            return None
        with self._battery_lock:
            fetched_at, cached = self._batteries.get(entity, (None, None))
            fresh = fetched_at is not None and time.monotonic() - fetched_at < self._BATTERY_TTL
            if fresh or entity in self._battery_reads:
                return cached
            self._battery_reads.add(entity)
        level = cached
        try:
            level = self._read_battery(entity, cached)
        finally:
            with self._battery_lock:
                # Stamped after the read, so a slow failure also counts for the full TTL.
                self._batteries[entity] = (time.monotonic(), level)
                self._battery_reads.discard(entity)
        return level

    def _read_battery(self, entity: str, previous: int | None) -> int | None:
        try:
            resp = self.session.get(f"{config.ha_url}/api/states/{entity}", timeout=self._STATE_TIMEOUT)
            if resp.status_code != 200:
                logger.error("Battery fetch HTTP %s", resp.status_code)
                return previous
            state = resp.json().get("state")
            if state is not None:
                level = float(state)
                if 0 <= level <= 100:
                    return int(level)
        except Exception as exc:
            logger.warning("Battery fetch error: %s", exc)
        return previous

    def _best_effort(self, what: str, call, *args) -> None:
        if not self.available:
            return
        try:
            call(*args)
        except HAError as exc:
            logger.warning("Could not send Home Assistant %s: %s", what, exc)

    def _call_service(self, service: str, data: dict) -> requests.Response:
        return self._post(f"/api/services/{service}", data)

    def _post(self, path: str, data: dict) -> requests.Response:
        try:
            resp = self.session.post(f"{config.ha_url}{path}", json=data, timeout=10)
            resp.raise_for_status()
            return resp
        except requests.HTTPError as exc:
            raise HAError(f"Home Assistant API error: {getattr(exc.response, 'status_code', '?')}") from exc
        except requests.RequestException as exc:
            # The exception text can contain the Home Assistant URL; keep only its kind.
            raise HAError(f"Home Assistant unreachable ({type(exc).__name__})") from exc
