#!/usr/bin/env python3
"""DoorOpener: a PIN keypad that opens doors through Home Assistant.

This module holds the routes and the request plumbing. The rest lives next door:
settings and the doors in ``config``, brute-force protection in ``security``, PIN
rules in ``pins``, when a PIN works in ``access``, users in ``users_store``, the
pass between a PIN and the door picked in ``passes``, recognising a user's phone
in ``phones``, the audit trail in ``audit``, its statistics in ``stats``, the
Home Assistant calls in ``ha_client`` and the admin panel inside Home Assistant in ``ingress``.

The admin panel answers in two places. Through ingress, Home Assistant has
already logged the user in, so a Home Assistant administrator gets straight in
and no cookie is involved. On DoorOpener's own port, it takes the admin password,
and is not offered at all when none is set (allowed only in an app).
"""

import atexit
import gzip
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import threading
from datetime import datetime
from functools import wraps
from pathlib import Path

from flask import (
    Flask, Response, abort, jsonify, make_response, render_template, request, send_from_directory, session, url_for,
)
from flask.sessions import SecureCookieSessionInterface
from werkzeug.exceptions import InternalServerError, RequestEntityTooLarge

import access
import config
import ingress
import stats
from audit import AuditLog
from config import get_current_time
from ha_client import HAClient, HAError
from passes import Passes
from phones import COOKIE as PHONE_COOKIE
from phones import MAX_AGE as PHONE_COOKIE_MAX_AGE
from phones import KnownPhones
from pins import (
    DEFAULT_PIN_LENGTH, PIN_MAX_LENGTH, PIN_MIN_LENGTH, check_password, generate_pin, is_valid_pin, secure_equals,
)
from security import (
    UNKNOWN_PHONES, AdminSessions, LocalProxyFix, RateLimiter, add_security_headers, client_identity,
)
from users_store import KEEP, InvalidUser, UserConflict, UserNotFound, UsersStore, UsersStoreError


def _manifest_version() -> str:
    """The version in config.yaml, which the standalone image carries next to the code.

    Compose passes no version, and 0.0.0 for every release would let browsers
    keep the old scripts and styles after an update (see _template_helpers).
    """
    try:
        manifest = Path(__file__).with_name("config.yaml").read_text(encoding="utf-8")
    except FileNotFoundError:
        return "0.0.0"
    found = re.search(r'^version:\s*"([^"]+)"', manifest, re.MULTILINE)
    return found.group(1) if found else "0.0.0"


# The Supervisor passes the version (BUILD_VERSION) when it builds the app image.
APP_VERSION = os.environ.get("APP_VERSION") or _manifest_version()

logger = logging.getLogger("dooropener")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _sh = logging.StreamHandler()
    _sh.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
    logger.addHandler(_sh)

# ---------------------------------------------------------------------------
# Application and shared objects
# ---------------------------------------------------------------------------
app = Flask(__name__)
if config.trusted_proxies:
    app.wsgi_app = LocalProxyFix(app.wsgi_app, config.trusted_proxies)
app.secret_key = config.secret_key or secrets.token_hex(32)


class _SessionInterface(SecureCookieSessionInterface):
    """The session cookie is HTTPS-only whenever the request itself came over HTTPS.

    That covers DoorOpener's own HTTPS and a trusted reverse proxy's (whose scheme
    LocalProxyFix applies), and still works over plain HTTP, where a Secure
    cookie would never come back and the keypad's CSRF check would always fail.
    """

    def get_cookie_secure(self, app):
        return request.is_secure


app.session_interface = _SessionInterface()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_PATH="/",
    MAX_CONTENT_LENGTH=64 * 1024,  # every endpoint takes a tiny JSON body
    CSRF_ENABLED=True,
)

_HERE = os.path.dirname(__file__)
USERS_STORE_PATH = os.environ.get("USERS_STORE_PATH", os.path.join(_HERE, "users.json"))
LOG_DIR = os.environ.get("DOOROPENER_LOG_DIR") or os.path.join(_HERE, "logs")

rate_limiter = RateLimiter()
admin_sessions = AdminSessions()
ha_client = HAClient()
users_store = UsersStore(
    USERS_STORE_PATH,
    key_file=config.pin_key_file or os.path.join(os.path.dirname(os.path.abspath(USERS_STORE_PATH)), "pin_key"),
)
audit_log = AuditLog(os.path.join(LOG_DIR, "log.txt"))
passes = Passes()
known_phones = KnownPhones(app.secret_key)

# Persist any coalesced usage counters on shutdown (record_use batches writes).
atexit.register(users_store.flush_touches)

if not config.doors:
    logger.warning("No doors configured: the keypad answers but opens nothing. Add one on the configuration page.")
else:
    # Users from before 3.0 had the one door; it is the first in the list now.
    try:
        if users_store.adopt_doors([config.doors[0].id]):
            logger.info("Users from an earlier version may open %s, the first door", config.doors[0].name)
    except UsersStoreError as e:
        logger.error("User store unavailable: %s", e)

if config.random_secret_warning:
    logger.warning("No secret_key configured: using a random one, so logins end at every restart.")
if config.test_mode:
    logger.warning("TEST MODE ENABLED: the door will NOT open. Disable test_mode before production use.")


def start_background_services() -> None:
    """Run in each gunicorn worker once the app is loaded (see gunicorn.conf.py)."""
    _in_background(ha_client.check_connection)
    if config.ha_app:
        ingress.serve(app)


# ---------------------------------------------------------------------------
# Request plumbing
# ---------------------------------------------------------------------------
def _visitor() -> ingress.Visitor | None:
    """The Home Assistant user, when the request came through Home Assistant (ingress)."""
    return ingress.visitor(request.environ)


@app.context_processor
def _template_helpers():
    # Asset URLs carry the version, so browsers may keep them until the next release.
    return {"asset": lambda name: url_for("static", filename=name, v=APP_VERSION), "app_version": APP_VERSION}


@app.before_request
def _prepare_request():
    """A CSRF token for every session (ingress requests have no session; see _csrf_token)."""
    if _visitor() is None:
        session.setdefault("_csrf_token", secrets.token_hex(32))


@app.after_request
def _finish_response(response):
    # Home Assistant shows the ingress pages in a frame of its own (same origin).
    response = add_security_headers(response, framable=_visitor() is not None)
    # Responses default to no-store. Static files may be cached: for good when the
    # URL names the version, for a day otherwise. The service worker itself is
    # always revalidated.
    cache = None
    if request.endpoint == "service_worker":
        cache = "no-cache"
    elif request.endpoint == "static":
        cache = "public, max-age=31536000, immutable" if request.args.get("v") else "public, max-age=86400"
    elif request.endpoint == "manifest_file":
        cache = "public, max-age=3600"
    if cache:
        response.headers["Cache-Control"] = cache
        response.headers.pop("Pragma", None)
    return _gzip(response)


_COMPRESSIBLE = ("text/", "application/json", "javascript", "manifest+json", "image/svg+xml")


def _gzip(response):
    """Compress text responses over 512 bytes, static files included, for clients that accept gzip."""
    if (
        response.status_code != 200
        or "Content-Encoding" in response.headers
        or not any(t in (response.content_type or "") for t in _COMPRESSIBLE)
        or "gzip" not in request.headers.get("Accept-Encoding", "")
    ):
        return response
    # A static file comes as a lazy file wrapper; the text ones are small enough to read.
    response.direct_passthrough = False
    data = response.get_data()
    compressed = gzip.compress(data, compresslevel=6)
    if len(data) > 512 and len(compressed) < len(data):
        response.set_data(compressed)  # also updates Content-Length
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Vary"] = "Accept-Encoding"
        etag = response.headers.get("ETag")
        if etag and etag.endswith('"'):  # a different body needs a different tag
            response.headers["ETag"] = etag[:-1] + '-gzip"'
    return response


def _error(message: str, code: int, **extra):
    """The one shape every JSON error takes."""
    return jsonify({"status": "error", "message": message, **extra}), code


# Everything the keypad says about a try, whatever is being opened. A wrong PIN, a
# refused one, a blocked keypad and a failure get the same answer, so the public
# side never tells what is behind it or whether that works; the audit log does.
OPENED = "OPENED"
NOT_OPENED = "NOT OPENED"
_OPENING_ENDPOINTS = ("open_door", "open_chosen_door")


def _not_opened(code: int = 401):
    return _error(NOT_OPENED, code)


@app.errorhandler(RequestEntityTooLarge)
def _too_large(_e):
    return _error("Request body too large", 413)


@app.errorhandler(InvalidUser)
def _invalid_user(e):
    return _error(str(e), 400)


@app.errorhandler(UserNotFound)
def _user_not_found(e):
    return _error(str(e), 404)


@app.errorhandler(UserConflict)
def _user_conflict(e):
    return _error(str(e), 409)


@app.errorhandler(UsersStoreError)
def _users_store_unavailable(e):
    # A corrupt users.json is left untouched rather than read as "no users".
    logger.error("User store unavailable: %s", e)
    if request.endpoint in _OPENING_ENDPOINTS:
        return _not_opened()
    return _error("User store unavailable (corrupt or unreadable); nothing was changed", 503)


@app.errorhandler(InternalServerError)
def _internal_error(_e):
    if request.endpoint in _OPENING_ENDPOINTS:
        return _not_opened()
    return _error("Internal server error", 500)


def _csrf_token() -> str:
    """The token pages send back in X-CSRF-Token.

    Through ingress there is no session cookie, so the token is bound to the
    ingress session's path instead, which only that browser knows.
    """
    if _visitor() is not None:
        return hmac.new(app.secret_key.encode(), request.script_root.encode(), hashlib.sha256).hexdigest()
    return session.get("_csrf_token", "")


def csrf_protected(view):
    """Reject the request unless X-CSRF-Token matches the expected token."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if app.config["CSRF_ENABLED"]:
            token = request.headers.get("X-CSRF-Token", "")
            expected = _csrf_token()
            if not token or not expected or not secure_equals(token, expected):
                return _error("Invalid or missing CSRF token", 403)
        return view(*args, **kwargs)
    return wrapper


def require_admin(view):
    """Reject the request unless it may use the admin panel (see _admin_refusal)."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        refusal = _admin_refusal()
        if refusal is not None:
            return refusal
        return view(*args, **kwargs)
    return wrapper


def _admin_refusal():
    """None for a request that may use the admin panel, else the error to answer it with."""
    visitor = _visitor()
    if visitor is not None:
        return None if visitor.admin else _error("For Home Assistant administrators only", 403)
    if not config.public_admin:
        return _error("The admin panel is in Home Assistant", 404)
    if not _admin_seconds_left():
        return _error("Authentication required", 401)
    return None


def _admin_seconds_left() -> int:
    """How long this browser's admin login still lasts; 0 when it has none."""
    return admin_sessions.seconds_left(session.get("admin"))


def _json_body() -> dict:
    """The request's JSON object, or {} for anything else."""
    body = request.get_json(force=True, silent=True)
    return body if isinstance(body, dict) else {}


def _minutes_until(moment: datetime) -> int:
    return max(1, math.ceil((moment - get_current_time()).total_seconds() / 60))


def _blocked(until: datetime):
    return _error("Too many failed attempts. Please try again later.", 429, blocked_until=until.timestamp())


def _count_failure(ip: str, session_id: str) -> None:
    """Count a refused PIN or admin password toward the hourly alert threshold.

    Tries during a block count too: with three wrong PINs to a block, the wrong ones
    alone would hardly ever get there. Crossing the threshold writes a GLOBAL_THRESHOLD audit entry and, outside test mode,
    raises a Home Assistant notification. Nobody is locked out.
    """
    if not rate_limiter.alarm.record():
        return
    attempts = rate_limiter.alarm.threshold
    audit_log.record(ip, session_id, "UNKNOWN", "GLOBAL_THRESHOLD", f"{attempts} refused tries within an hour")
    logger.warning("%d refused tries within an hour, the latest from %s", attempts, ip)
    _alert(f"{attempts} PINs or admin passwords refused within an hour, the latest from {ip}.")


def _alert(what: str) -> None:
    """Raise the brute-force notification in Home Assistant, except in test mode."""
    if not config.test_mode:
        _in_background(ha_client.notify, "DoorOpener: possible brute force",
                       f"{what} The audit log in the DoorOpener admin panel has the details.")


def _in_background(fn, *args) -> None:
    """Run *fn* without holding up the response."""
    threading.Thread(target=fn, args=args, daemon=True).start()


def _audit_admin(status: str, details: str) -> None:
    visitor = _visitor()
    if visitor is not None:
        audit_log.record("Home Assistant", "ingress", f"ADMIN ({visitor.name})", status, details)
        return
    ip, session_id = client_identity()
    audit_log.record(ip, session_id, "ADMIN", status, details)


# ---------------------------------------------------------------------------
# Keypad
# ---------------------------------------------------------------------------
# The PIN is right, but this user may open none of the doors asked for.
NOT_ALLOWED = "NOT_ALLOWED"


@app.route("/")
def index():
    if _visitor() is not None:  # Home Assistant opens straight onto the admin panel
        return admin()
    return _keypad(())


@app.route("/<shortcut>")
def shortcut(shortcut: str):
    """A link straight to some doors, the same for everyone: /barrier, /barrier+door.

    The PIN still decides: of these doors, the ones it may open. One opens at once.
    """
    if _visitor() is not None:
        return admin()
    targets = _shortcut_doors(shortcut)
    if not targets:
        abort(404)
    return _keypad(targets)


def _shortcut_doors(text: str) -> tuple[config.Door, ...] | None:
    """The doors a shortcut names, in the configuration's order; None if it names one that is not there."""
    ids = text.split("+")
    if any(config.door(door_id) is None for door_id in ids):
        return None
    return tuple(door for door in config.doors if door.id in ids)


def _keypad(targets: tuple[config.Door, ...]):
    shown = targets or config.doors
    # A page for one door shows that door's battery; with several, the tiles do.
    battery_door = shown[0].id if len(shown) == 1 and shown[0].battery_entity else ""
    return render_template(
        "index.html",
        csrf_token=_csrf_token(),
        public_admin=config.public_admin,
        targets=targets,
        shortcut="+".join(door.id for door in targets),
        title=_names(targets, " & ") if targets else "DoorOpener",
        battery_door=battery_door,
        no_doors=not config.doors,
    )


def _names(doors, joiner: str = " or ") -> str:
    return joiner.join(door.name for door in doors)


def _door_json(door: config.Door) -> dict:
    return {"id": door.id, "name": door.name, "icon": door.icon, "battery": bool(door.battery_entity)}


@app.route("/service-worker.js")
def service_worker():
    return send_from_directory(app.static_folder, "service-worker.js", mimetype="application/javascript")


with open(os.path.join(app.static_folder, "manifest.webmanifest"), encoding="utf-8") as _manifest_file:
    _MANIFEST = json.load(_manifest_file)


@app.route("/manifest.webmanifest")
def manifest_file():
    """The keypad's web app manifest. A shortcut page gets one of its own (?to=barrier),
    so it can sit on the home screen as an icon of its own, named after its doors."""
    manifest = dict(_MANIFEST)
    if request.args.get("to"):
        targets = _shortcut_doors(request.args["to"])
        if not targets:
            return _error("No such door", 404)
        link = "/" + "+".join(door.id for door in targets)
        name = _names(targets, " & ")
        manifest.update(id=link, start_url=link, name=name, short_name=name)
    elif len(config.doors) > 1:
        # A long press on the app icon offers each door (Android).
        manifest["shortcuts"] = [{"name": door.name, "url": "/" + door.id} for door in config.doors]
    return Response(json.dumps(manifest), mimetype="application/manifest+json")


@app.route("/health")
def health():
    """Liveness probe for the Supervisor watchdog."""
    return jsonify({"status": "ok", "version": APP_VERSION})


@app.route("/battery")
def battery():
    """A door's battery level (?door=barrier), or the only door's. Cached for 60s; None without a sensor."""
    door_id = request.args.get("door")
    door = config.door(door_id) if door_id else (config.doors[0] if len(config.doors) == 1 else None)
    return jsonify({"level": ha_client.get_battery_level(door.battery_entity) if door else None})


# PINs are checked one at a time. Side by side, a burst of guesses would all pass the
# block check before the first wrong one is counted. It also keeps a flood from
# filling the memory and CPU shared with Home Assistant: each check hashes with 16 MB.
_pin_check = threading.Lock()

# A block of unknown phones this long means somebody keeps trying, however slowly.
ALERT_BLOCK_MINUTES = 60


@app.route("/open-door", methods=["POST"])
@csrf_protected
def open_door():
    """A PIN, and from a shortcut page the doors it names.

    Of those doors (all of them from the main link), the ones this user may open:
    one opens at once; several come back as a choice, with a pass for the tile the
    user taps (see open_chosen_door).
    """
    ip, session_id = client_identity()

    body = _json_body()
    pin = body.get("pin")
    if pin is None:
        return _error("PIN required", 400)
    targets = _requested_doors(body.get("doors"))
    if targets is None:
        return _error("Unknown door", 400)

    with _pin_check:
        granted = _check_pin(pin, targets, ip, session_id)
    if granted is None:
        return _not_opened()  # not why, nor that it is blocked: a guesser would only wait it out

    user, doors = granted
    if len(doors) == 1:
        response = make_response(_open(doors[0], user, ip, session_id))
        if response.status_code != 200:
            return response  # without the phone cookie, which would tell the PIN was right
    else:
        audit_log.record(ip, session_id, user, "CHOICE", f"Right PIN, asked which door: {_names(doors)}")
        response = jsonify({
            "status": "choose",
            "pass": passes.issue(user, [door.id for door in doors], session_id),
            "expires_in": passes.ttl,
            "doors": [_door_json(door) for door in doors],
        })
    _remember_phone(response, user)
    return response


def _check_pin(pin, targets, ip: str, session_id: str) -> tuple[str, tuple[config.Door, ...]] | None:
    """Whose PIN it is and the doors it may open now, or None after counting and logging the refusal.

    Call it holding ``_pin_check``.
    """
    counter = _phone_owner() or UNKNOWN_PHONES
    blocked_until = rate_limiter.pins.blocked_until(counter)
    if blocked_until:
        audit_log.record_repeated(ip, session_id, "UNKNOWN", "BLOCKED",
                                  f"Blocked for {_minutes_until(blocked_until)} more min")
        _count_failure(ip, session_id)
        return None
    if not is_valid_pin(pin):
        _wrong_pin(counter, ip, session_id, "INVALID_FORMAT", "Invalid PIN format")
        return None

    now = get_current_time()
    _retire_finished_guests(now)
    user, refusal = users_store.authorize(pin, now)
    doors: tuple[config.Door, ...] = ()
    if refusal is None:
        doors = _doors_for(user, targets)
        if not doors:
            refusal = NOT_ALLOWED
    if refusal:
        _refuse(counter, ip, session_id, user, refusal, targets)
        return None
    return user, doors


@app.route("/open-door/choice", methods=["POST"])
@csrf_protected
def open_chosen_door():
    """The tile the user tapped, with the pass their PIN earned a moment ago."""
    ip, session_id = client_identity()
    body = _json_body()
    door = config.door(str(body.get("door") or ""))
    user = passes.redeem(str(body.get("pass") or ""), door.id if door else "", session_id)
    if user is None or door is None:
        return _not_opened(410)
    return _open(door, user, ip, session_id)


def _requested_doors(raw) -> tuple[config.Door, ...] | None:
    """The doors a shortcut page sent: () for none (the main link), None for an unknown one."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or not raw or not all(isinstance(door_id, str) for door_id in raw):
        return None
    return _shortcut_doors("+".join(raw))


def _doors_for(user: str, targets: tuple[config.Door, ...]) -> tuple[config.Door, ...]:
    allowed = set(users_store.profile(user)["doors"])
    return tuple(door for door in (targets or config.doors) if door.id in allowed)


def _refuse(counter: str, ip: str, session_id: str, user: str | None, reason: str, targets) -> None:
    """Count a refused PIN like any wrong one: a block that came later would say it exists.

    Its schedule, dates, uses or doors said no; the audit log has which. From a
    phone that opened with this same user's PIN before, the try does not count:
    a child at the door too early must not block the whole household's address.
    """
    where = f" ({_names(targets)})" if targets else ""
    if user is not None and not config.test_mode:
        _in_background(ha_client.access_refused, user, reason, [door.id for door in targets])
    if user is not None and _phone_knows(user):
        audit_log.record(ip, session_id, user, reason, f"The user's own phone, not counted{where}")
        return
    _wrong_pin(counter, ip, session_id, reason, "Invalid PIN" + where, user=user or "UNKNOWN")


def _phone_knows(user: str) -> bool:
    return known_phones.knows(request.cookies.get(PHONE_COOKIE), user, users_store.profile(user)["phone_key"])


def _phone_owner() -> str | None:
    """The user who last opened a door from this phone, or None for an unknown phone.

    A phone is forgotten when its user is switched off, deleted, or gets a new PIN.
    """
    cookie = request.cookies.get(PHONE_COOKIE)
    for user in reversed(known_phones.users(cookie)):
        profile = users_store.profile(user)
        if profile["active"] and known_phones.knows(cookie, user, profile["phone_key"]):
            return user
    return None


def _remember_phone(response, user: str) -> None:
    key = users_store.profile(user)["phone_key"]
    if key:
        response.set_cookie(PHONE_COOKIE, known_phones.remember(request.cookies.get(PHONE_COOKIE), user, key),
                            max_age=PHONE_COOKIE_MAX_AGE, httponly=True, samesite="Lax",
                            secure=request.is_secure, path="/")


def _retire_finished_guests(now: datetime) -> None:
    """Switch off the guests whose end date passed or whose uses ran out, and log it."""
    try:
        finished = users_store.retire(now)
    except UsersStoreError:
        return  # the request that follows reports it
    except OSError as e:  # a full disk keeps nobody else out; the guests are off in memory
        logger.error("Could not save that finished guests are switched off: %s", e)
        return
    for user, reason in finished:
        why = "end date passed" if reason == access.EXPIRED else "all uses used"
        audit_log.record("DoorOpener", None, user, "SWITCHED_OFF", f"Guest switched off: {why}")


def _wrong_pin(counter: str, ip: str, session_id: str, status: str, details: str, user: str = "UNKNOWN") -> None:
    """Count and log a refused try. *details* is for the audit log only."""
    blocked_until = rate_limiter.pins.fail(counter)
    _count_failure(ip, session_id)
    if not blocked_until:
        audit_log.record(ip, session_id, user, status, details)
        return
    minutes = _minutes_until(blocked_until)
    audit_log.record(ip, session_id, user, status, f"{details}; blocked for {minutes} min")
    if counter == UNKNOWN_PHONES and minutes >= ALERT_BLOCK_MINUTES:
        _alert(f"Phones that never opened a door are blocked for {minutes} minutes after repeated wrong PINs, "
               f"the latest from {ip}. All other phones still work. To let a new phone in, restart DoorOpener.")


def _open(door: config.Door, user: str, ip: str, session_id: str):
    test = " (TEST MODE)" if config.test_mode else ""
    if not config.test_mode:
        try:
            ha_client.open_door(door)
        except HAError as e:
            # A valid PIN that did not open the door belongs in the audit trail.
            logger.error("Opening %s failed: %s", door.name, e)
            audit_log.record(ip, session_id, user, "FAILURE", f"{door.name}: {e}")
            return _not_opened()
    note = _record_use(user)
    audit_log.record(ip, session_id, user, "SUCCESS", f"{door.name} opened{test}" + (f"; {note}" if note else ""))
    if not config.test_mode:
        _in_background(ha_client.door_opened, user, door)
    # No name: a PIN seen over a shoulder does not also say whose it is.
    return jsonify({"status": "success", "door": door.id, "message": OPENED})


def _record_use(username: str) -> str | None:
    """Count a use; returns what to note in the log. Never fails a door that already opened."""
    try:
        return users_store.record_use(username, get_current_time())
    except Exception as e:
        logger.warning("Could not record a use for %s: %s", username, e)
        return None


# ---------------------------------------------------------------------------
# Admin: session
# ---------------------------------------------------------------------------
@app.route("/admin")
def admin():
    visitor = _visitor()
    if visitor is not None and not visitor.admin:
        return render_template("admin.html", notice="DoorOpener's admin panel is for Home Assistant "
                                                    "administrators."), 403
    if visitor is None and not config.public_admin:
        # Not where it is instead: this page is public.
        return render_template("admin.html", notice="Not available here."), 404
    seconds_left = 0 if visitor else _admin_seconds_left()
    return render_template(
        "admin.html",
        csrf_token=_csrf_token(),
        ha_user=visitor.name if visitor else None,
        is_authenticated=visitor is not None or seconds_left > 0,
        seconds_left=seconds_left,
        test_mode=config.test_mode,
    )


def _password_login_only(view):
    """The password login exists only on DoorOpener's own port, and only with a password set."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if _visitor() is not None or not config.public_admin:
            return _error("Not available here", 404)
        return view(*args, **kwargs)
    return wrapper


@app.route("/admin/auth", methods=["POST"])
@_password_login_only
@csrf_protected
def admin_auth():
    ip, session_id = client_identity()

    blocked_until = rate_limiter.admin_ip.blocked_until(ip)
    if blocked_until:
        audit_log.record_repeated(ip, session_id, "ADMIN", "ADMIN_BLOCKED",
                                  f"Blocked for {_minutes_until(blocked_until)} more min")
        return _blocked(blocked_until)

    body = _json_body()
    if not check_password(str(body.get("password") or "").strip(), config.admin_password):
        blocked_until = rate_limiter.admin_ip.fail(ip)
        _count_failure(ip, session_id)
        details = "Invalid admin password"
        if blocked_until:
            details += f"; blocked for {_minutes_until(blocked_until)} min"
        audit_log.record(ip, session_id, "ADMIN", "ADMIN_FAILURE", details)
        return _error("Invalid admin password", 403)

    rate_limiter.admin_ip.reset(ip)
    session["admin"] = admin_sessions.start()
    audit_log.record(ip, session_id, "ADMIN", "ADMIN_SUCCESS", "Admin login")
    return jsonify({"status": "success"})


@app.route("/admin/check-auth")
@_password_login_only
def admin_check_auth():
    seconds_left = _admin_seconds_left()
    return jsonify({"authenticated": seconds_left > 0, "seconds_left": seconds_left})


@app.route("/admin/logout", methods=["POST"])
@_password_login_only
@csrf_protected
def admin_logout():
    admin_sessions.end(session.pop("admin", None))
    return jsonify({"status": "success", "message": "Logged out successfully"})


# ---------------------------------------------------------------------------
# Admin: audit log
# ---------------------------------------------------------------------------
@app.route("/admin/logs")
@require_admin
def admin_logs():
    return jsonify({"logs": audit_log.tail()})


@app.route("/admin/stats")
@require_admin
def admin_stats():
    return jsonify(stats.summarize(audit_log.entries(), get_current_time()))


@app.route("/admin/logs/clear", methods=["POST"])
@require_admin
@csrf_protected
def admin_logs_clear():
    mode = str(_json_body().get("mode") or "all").lower()
    if mode not in ("all", "test_only"):
        return _error("Invalid mode", 400)
    removed, kept = audit_log.clear(test_only=mode == "test_only")
    _audit_admin("ADMIN_LOGS_CLEAR", f"mode={mode}, removed={removed}, kept={kept}")
    return jsonify({"status": "ok", "mode": mode, "removed": removed, "kept": kept})


# ---------------------------------------------------------------------------
# Admin: users
# ---------------------------------------------------------------------------
@app.route("/admin/users")
@require_admin
def admin_users_list():
    _retire_finished_guests(get_current_time())
    return jsonify({
        "users": [{**user, "can_edit": True} for user in users_store.list_users()["users"]],
        "doors": [_door_json(door) for door in config.doors],
    })


def _door_ids(raw) -> list[str]:
    """The doors an admin ticked for a user; each must be a configured door."""
    if not isinstance(raw, list) or not all(isinstance(door_id, str) for door_id in raw):
        raise InvalidUser("doors must be a list of door ids")
    unknown = [door_id for door_id in raw if config.door(door_id) is None]
    if unknown:
        raise InvalidUser("No such door: " + ", ".join(unknown))
    return raw


@app.route("/admin/users", methods=["POST"])
@require_admin
@csrf_protected
def admin_users_create():
    body = _json_body()
    username, pin = body.get("username"), body.get("pin")
    if not username or not pin:
        return _error("username and pin are required", 400)
    users_store.create_user(username, pin, body.get("active", True), body.get("access"),
                            doors=_door_ids(body.get("doors", [])))
    _audit_admin("ADMIN_USER_CREATE", f"username={username}")
    return jsonify({"status": "created"}), 201


@app.route("/admin/users/<username>", methods=["PUT"])
@require_admin
@csrf_protected
def admin_users_update(username: str):
    body = _json_body()
    users_store.update_user(username, pin=body.get("pin"), active=body.get("active"),
                            access_rules=body.get("access", KEEP),
                            doors=_door_ids(body["doors"]) if "doors" in body else KEEP,
                            now=get_current_time())
    _audit_admin("ADMIN_USER_UPDATE", f"username={username}")
    return jsonify({"status": "updated"})


@app.route("/admin/users/<username>", methods=["DELETE"])
@require_admin
@csrf_protected
def admin_users_delete(username: str):
    users_store.delete_user(username)
    _audit_admin("ADMIN_USER_DELETE", f"username={username}")
    return jsonify({"status": "deleted"})


@app.route("/admin/generate-pin")
@require_admin
def admin_generate_pin():
    """A random PIN that no user has (disabled ones included) and nobody would guess first.

    Nothing is reserved: creating the user still checks for duplicates.
    """
    try:
        length = int(request.args.get("length", DEFAULT_PIN_LENGTH))
    except ValueError:
        length = 0
    if not PIN_MIN_LENGTH <= length <= PIN_MAX_LENGTH:
        return _error(f"length must be {PIN_MIN_LENGTH}-{PIN_MAX_LENGTH}", 400)
    pin = generate_pin(length, users_store.pin_taken)
    if pin is None:
        return _error(f"No unused {length}-digit PIN is left", 409)
    return jsonify({"pin": pin})


# ---------------------------------------------------------------------------
# Entry point (development only; the add-on runs gunicorn)
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    _debug = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    if _debug:
        logger.warning(
            "FLASK_DEBUG is enabled: the Werkzeug debugger allows remote code execution "
            "from the browser. NEVER enable it in production."
        )
    app.run(host="0.0.0.0", port=config.server_port, debug=_debug)  # nosec B104
