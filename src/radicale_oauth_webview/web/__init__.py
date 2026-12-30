"""Web calendar for Radicale: OIDC sign-in, calendar/task views, settings.

Configuration (environment variables):

  WEB_SECRET_KEY                   required, 32+ characters, signs session cookies
  RADICALE_APPPASS_SERVICE_SECRET  required, shared with the Radicale plugin
  OIDC_ISSUER                      required, e.g. https://auth.example.com/application/o/calendar/
                                   (the issuer the provider reports, apart from a trailing slash)
  OIDC_CLIENT_ID                   required
  OIDC_CLIENT_SECRET               required for confidential clients
  OIDC_USERNAME_CLAIM              default: preferred_username
  OIDC_GROUPS_CLAIM                default: groups
  OIDC_ALLOWED_GROUPS              comma-separated; if set, user must be in one
  OIDC_SCOPES                      default: "openid profile email"
  LOWERCASE_USERNAMES              default: true (pair with Radicale lc_username = True)
  RADICALE_INTERNAL_URL            default: http://radicale:5232 (compose.yaml sets
                                   Radicale's fixed internal address)
  RADICALE_URL                     public DAV URL shown for device setup
  DEFAULT_TIMEZONE                 default: UTC
  RADICALE_APPPASS_DB              SQLite path shared with the Radicale plugin
  SITE_NAME                        shown in the header and tab title (default: Radicale)
  WEB_INSECURE_COOKIES             set to 1 only for local http testing
"""

from __future__ import annotations

import codecs
import functools
import hmac
import logging
import os
import re
import secrets
import threading
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable, Mapping, Optional, cast
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from authlib.integrations.base_client.errors import MismatchingStateError
from authlib.integrations.flask_client import OAuth
from flask import (Flask, Request, Response, abort, current_app, flash, g, redirect,
                   render_template, request, session, url_for)
import requests
from werkzeug.middleware.proxy_fix import ProxyFix

from radicale_oauth_webview import service
from radicale_oauth_webview.web import calview, edits, icaledit
from radicale_oauth_webview.web.dav import (ETAG_RE, IMPORT_TIMEOUT, KINDS, Collection, DavClient,
                                            DavConflict, DavError, DavNotFound, DavTimeout)
from radicale_oauth_webview.web.logsafe import log_safe
from radicale_oauth_webview.store import MAX_LABEL_LEN, Store, UserSettings, valid_username

MAX_COLLECTION_NAME = 80
MAX_SEARCH_TEXT = 100  # characters of a search; the rest is cut off
MAX_SEARCH_RESULTS = 200
SEARCH_BACK, SEARCH_AHEAD = timedelta(days=365), timedelta(days=730)  # from today
SESSION_MAX_AGE = timedelta(hours=12)  # from sign-in, however active the session
MAX_REQUEST_BODY = 64 * 1024  # the longest form but the import, an event's, stays below it
MAX_IMPORT_BYTES = 2 * 1024 * 1024  # of the uploaded file
MAX_IMPORT_BODY = MAX_IMPORT_BYTES + MAX_REQUEST_BODY  # the file and the form around it
MAX_IMPORT_ENTRIES = 2000  # Radicale makes everyone wait while it writes them
# An import can hold a web thread for minutes, as the PUT, the PROPPATCH and a clean-up
# DELETE may each wait IMPORT_TIMEOUT, so only one runs at a time in each process: more
# of them could take every thread.
_IMPORT_LOCK = threading.Lock()
IDP_TIMEOUT = 10  # seconds, for each request to the identity provider
# The expiry choices for a new app password: form value to days, None for never.
EXPIRY_CHOICES = {"": None, "30": 30, "90": 90, "365": 365}
MIN_SECRET_KEY_LEN = 32  # a short key could be guessed offline from one cookie
_MONTH_RE = re.compile(r"([0-9]{4})-([0-9]{2})")
# What Radicale drops from a file before it reads it: these control characters, then
# empty lines.
_DROPPED_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_EMPTY_LINE_RE = re.compile(r"^[ \t]*\r?\n", re.MULTILINE)
# A logical line that starts an event, a task or a card, with the optional group and
# parameters. It says what a file holds; _count_entries() says how much.
_BEGIN_RE = re.compile(r"(?:[\w-]+\.)?BEGIN(?:;.*)?:(VEVENT|VTODO|VCARD)", re.IGNORECASE)
# A logical line that closes a component. Radicale takes the space out of "END :" when a
# "TZID=" comes before it with no colon in between.
_END_RE = re.compile(r"(?:[\w-]+\.)?END ?[;:]", re.IGNORECASE)
# Of those, exactly the ones that close something other than an entry.
_OTHER_END_RE = re.compile(
    r"(?:[\w-]+\.)?END:(?:VCALENDAR|VTIMEZONE|STANDARD|DAYLIGHT|VALARM)", re.IGNORECASE)


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _month_arg(text: str) -> Optional[tuple[int, int]]:
    """(year, month) for YYYY-MM in the years the views allow, else None."""
    m = _MONTH_RE.fullmatch(text)
    if not m:
        return None
    year, month = int(m.group(1)), int(m.group(2))
    return (year, month) if 1 <= month <= 12 and 1900 <= year <= 2200 else None


def _back_url(origin: str, at: str, default_day: date) -> tuple[str, str]:
    """(address, label) of the way back to the month or agenda view a request names.

    Only the two view names count and url_for() builds the address, so nothing in
    the request can point the link elsewhere. Otherwise it is default_day's month.
    """
    if origin == "agenda" and edits.day_arg(at):
        return url_for("agenda", start=at), "Back to agenda"
    if not (origin == "month" and _month_arg(at)):
        at = f"{default_day:%Y-%m}"
    return url_for("calendar", month=at), "Back to calendar"


def _origin_args(origin: str, at: str) -> dict[str, str]:
    """The query that carries the view and position to go back to on to another
    page, empty unless _back_url() would use them."""
    if (origin == "agenda" and edits.day_arg(at)) or (origin == "month" and _month_arg(at)):
        return {"from": origin, "at": at}
    return {}


def _setup_vars(url: str) -> dict[str, Any]:
    """What the device setup help shows of RADICALE_URL, whole and in parts.

    Only the whole address when it can't be split: a typo in it must not break the
    pages with the help, least of all the one that shows a just-stored password.
    """
    try:
        # Without "//", a value with no scheme would be read as a path.
        parts = urlsplit(url if "//" in url else f"//{url}")
    except ValueError:
        # The exception's text can quote a password written into the address.
        current_app.logger.warning("RADICALE_URL can't be parsed as a URL; leaving out "
                                   "the iPhone, iPad and Mac setup help")
        return dict(radicale_url=url)
    name, colon, port = parts.netloc.rpartition(":")
    if not (colon and port.isdigit()):  # no port; an IPv6 address has colons too
        name, port = parts.netloc, "80" if parts.scheme == "http" else "443"
    return dict(radicale_url=url, dav_host=parts.netloc, dav_name=name, dav_port=port,
                dav_ssl=parts.scheme != "http", dav_path=parts.path.rstrip("/") + "/")


def _joined_lines(text: str, spaces_are_blank: bool) -> list[str]:
    """The lines of an uploaded file, joined as Radicale's parser joins them.

    A folded line goes on the one before, as does any line after one that says
    quoted-printable and ends in "=", which is dropped. A blank line stops both. Releases
    of vobject differ in what is blank: any whitespace, or only an empty line.
    """
    lines: list[list[str]] = [[]]
    quoted, tail = False, ""  # whether the current line says quoted-printable so far
    for line in _EMPTY_LINE_RE.sub("", _DROPPED_RE.sub("", text)).split("\n"):
        line = line.rstrip("\r")
        if not (line.strip() if spaces_are_blank else line):
            lines.append([])
            quoted, tail = False, ""
            continue
        if quoted and lines[-1] and lines[-1][-1].endswith("="):
            lines[-1][-1] = lines[-1][-1][:-1]
            lines[-1].append(line)
        elif line[0] in " \t":
            line = line[1:]
            lines[-1].append(line)
        else:
            lines.append([line])
            quoted, tail = False, ""
        seen = (tail + line).lower()
        quoted = quoted or "quoted-printable" in seen
        tail = seen[-15:]  # enough for the word to be split between two lines
    return [joined for joined in map("".join, lines) if joined]


def _count_entries(lines: list[str], vcard: bool) -> int:
    """No fewer than the entries Radicale would store from a file's joined lines.

    It counts the lines that close an entry, not those that open one: PROFILE opens a card
    too for some releases of vobject, and the name after BEGIN can be spelled or encoded
    in many ways, where every other END line counts whatever name it has.
    """
    closing = [bool(_END_RE.match(line)) and not _OTHER_END_RE.fullmatch(line)
               for line in lines]
    # A card that PROFILE opened needs no END if the file stops inside it.
    return sum(closing) + (vcard and not closing[-1])


def _import_components(data: bytes) -> tuple[bool, bool]:
    """(events, tasks) in an uploaded file, both False for a file of contacts.

    Anything that isn't a file to import is a 400.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        abort(400, "That file isn't UTF-8 text, so nothing was imported.")
    first = next((line.strip().upper() for line in text.splitlines() if line.strip()), "")
    if first not in ("BEGIN:VCALENDAR", "BEGIN:VCARD"):
        abort(400, "That isn't an .ics or .vcf file, so nothing was imported.")
    calendar = first == "BEGIN:VCALENDAR"
    readings = [_joined_lines(text, spaces_are_blank) for spaces_are_blank in (True, False)]
    if max(_count_entries(lines, not calendar) for lines in readings) > MAX_IMPORT_ENTRIES:
        abort(400, f"That file has more than {MAX_IMPORT_ENTRIES} entries, so nothing was "
                   "imported.")
    kinds = {m.group(1).upper()
             for lines in readings for m in map(_BEGIN_RE.fullmatch, lines) if m}
    events, tasks = calendar and "VEVENT" in kinds, calendar and "VTODO" in kinds
    if not (events or tasks or (not calendar and "VCARD" in kinds)):
        abort(400, "That file has no events, tasks or contacts, so nothing was imported.")
    return events, tasks


def time_now() -> int:
    """Seconds since the epoch; a function so tests can move the clock."""
    return int(datetime.now(timezone.utc).timestamp())


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"environment variable {name} is required")
    return value


def config_from_env() -> dict:
    return dict(
        SECRET_KEY=_required("WEB_SECRET_KEY"),
        SERVICE_SECRET=_required("RADICALE_APPPASS_SERVICE_SECRET"),
        OIDC_ISSUER=_required("OIDC_ISSUER"),
        OIDC_CLIENT_ID=_required("OIDC_CLIENT_ID"),
        OIDC_CLIENT_SECRET=os.environ.get("OIDC_CLIENT_SECRET", ""),
        OIDC_SCOPES=os.environ.get("OIDC_SCOPES", "openid profile email"),
        USERNAME_CLAIM=os.environ.get("OIDC_USERNAME_CLAIM", "preferred_username"),
        GROUPS_CLAIM=os.environ.get("OIDC_GROUPS_CLAIM", "groups"),
        ALLOWED_GROUPS={g.strip() for g in
                        os.environ.get("OIDC_ALLOWED_GROUPS", "").split(",") if g.strip()},
        LOWERCASE_USERNAMES=_env_bool("LOWERCASE_USERNAMES", True),
        RADICALE_INTERNAL_URL=os.environ.get("RADICALE_INTERNAL_URL", "http://radicale:5232"),
        RADICALE_URL=os.environ.get("RADICALE_URL", ""),
        DEFAULT_TIMEZONE=os.environ.get("DEFAULT_TIMEZONE", "UTC"),
        SITE_NAME=os.environ.get("SITE_NAME", "Radicale").strip() or "Radicale",
        DB_PATH=None,
        SESSION_COOKIE_SECURE=not _env_bool("WEB_INSECURE_COOKIES", False),
    )


def username_from_claims(claims: Mapping[str, Any], cfg: Mapping[str, Any]) -> Optional[str]:
    """Map verified OIDC claims to a Radicale username, or None to deny."""
    claim = cfg["USERNAME_CLAIM"]
    username = claims.get(claim)
    if not isinstance(username, str):
        return None
    if claim == "email" and claims.get("email_verified") is not True:
        return None
    # Check before lowercasing: the Kelvin sign (U+212A) lowercases to an
    # ASCII k, which would let a different IdP account sign in as an
    # existing user. Lowercasing a valid name keeps it valid; the check
    # after it stays as a second layer.
    if not valid_username(username):
        return None
    if cfg["LOWERCASE_USERNAMES"]:
        username = username.lower()
    if not valid_username(username):
        return None
    allowed = cfg["ALLOWED_GROUPS"]
    if allowed:
        groups = claims.get(cfg["GROUPS_CLAIM"]) or []
        if isinstance(groups, str):
            groups = [groups]
        if not allowed.intersection(groups):
            return None
    return username


def _zone(name: Optional[str], fallback: str) -> ZoneInfo:
    for candidate in (name, fallback, "UTC"):
        if candidate:
            try:
                return ZoneInfo(candidate)
            except (ZoneInfoNotFoundError, ValueError):
                continue
    return ZoneInfo("UTC")


def fmt_clock(value: Any, clock24: bool) -> str:
    if not isinstance(value, datetime):
        return ""
    if clock24:
        return f"{value:%H:%M}"
    hour = value.hour % 12 or 12
    suffix = "am" if value.hour < 12 else "pm"
    return f"{hour}{'' if value.minute == 0 else f':{value.minute:02d}'}{suffix}"


def fmt_date(value: Any) -> str:
    if isinstance(value, datetime):
        value = value.date()
    if not isinstance(value, date):
        return ""
    return f"{value:%a}, {value:%b} {value.day}, {value.year}"


def fmt_range(start: Any, end: Any, all_day: bool, clock24: bool) -> str:
    if all_day:
        last = end - timedelta(days=1)
        if last <= start:
            return f"{fmt_date(start)} · all day"
        return f"{fmt_date(start)} – {fmt_date(last)} · all day"
    if start.date() == end.date():
        if start == end:
            return f"{fmt_date(start)} · {fmt_clock(start, clock24)}"
        return f"{fmt_date(start)} · {fmt_clock(start, clock24)} – {fmt_clock(end, clock24)}"
    return (f"{fmt_date(start)} {fmt_clock(start, clock24)} – "
            f"{fmt_date(end)} {fmt_clock(end, clock24)}")


class _Request(Request):
    # A property, not a value set on the request: Flask 3.0 has no setter for it. Flask
    # 3.1 has one, which mypy says this hides.
    @property  # type: ignore[misc]
    def max_content_length(self) -> Optional[int]:  # type: ignore[override]
        # The import alone takes a large body, and only from a signed-in user.
        if self.endpoint == "import_collection" and session.get("user"):
            return MAX_IMPORT_BODY
        return current_app.config["MAX_CONTENT_LENGTH"]


class _App(Flask):
    request_class = _Request

    def log_exception(self, exc_info) -> None:
        # Flask's own line has the percent-decoded path, which can hold a
        # newline or a control character.
        self.logger.error("Exception on %s [%s]", log_safe(request.path),
                          log_safe(request.method), exc_info=exc_info)


def create_app(test_config: Optional[dict] = None) -> Flask:
    app = _App(__name__)
    app.config.update(config_from_env() if test_config is None else test_config)
    if len(app.config["SECRET_KEY"]) < MIN_SECRET_KEY_LEN:
        raise RuntimeError(f"WEB_SECRET_KEY must be at least {MIN_SECRET_KEY_LEN} characters")
    # Flask encodes the key on every request, to sign and read session cookies.
    if not service.encodes_as_utf8(app.config["SECRET_KEY"]):
        raise RuntimeError("WEB_SECRET_KEY must be valid UTF-8")
    if len(app.config["SERVICE_SECRET"]) < service.MIN_SECRET_LEN:
        raise RuntimeError("RADICALE_APPPASS_SERVICE_SECRET is too short")
    service.check_encodes_as_utf8(app.config["SERVICE_SECRET"])
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_NAME="cal_session",
        PERMANENT_SESSION_LIFETIME=SESSION_MAX_AGE,
        MAX_CONTENT_LENGTH=MAX_REQUEST_BODY,
    )
    # Trust one proxy hop (Traefik) for scheme/host so redirect URIs are https.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)  # type: ignore[method-assign]
    # Flask leaves the level unset, and gunicorn leaves the root logger at
    # WARNING, which would drop the audit lines.
    app.logger.setLevel(logging.INFO)

    def audit(action: str, username: str, **fields: str) -> None:
        """Log one line about a sign-in, refused or not, or a change that succeeded."""
        # Every value is quoted: log_safe() leaves spaces and "=" as they are, so
        # a bare label could pass for more fields.
        shown = " ".join(f'{key}="{log_safe(value, 128)}"'
                         for key, value in {"user": username, **fields}.items())
        app.logger.info("audit action=%s %s", action, shown)

    store = Store(app.config.get("DB_PATH"))
    timezones = sorted(available_timezones())

    oauth = OAuth(app)
    issuer = app.config["OIDC_ISSUER"].rstrip("/")
    app.extensions["oidc_client"] = oauth.register(
        "oidc",
        client_id=app.config["OIDC_CLIENT_ID"],
        client_secret=app.config["OIDC_CLIENT_SECRET"] or None,
        server_metadata_url=issuer + "/.well-known/openid-configuration",
        # Without this, Authlib 1.10 and later take the issuer from
        # app.config["OIDC_ISSUER"] and refuse a provider whose issuer differs from it
        # only by a trailing slash. With None they check that the metadata URL is built
        # from the provider's issuer, which allows for the slash.
        issuer=None,
        # Those versions also URL-encode the client ID and secret in the token request, so
        # a provider that doesn't decode them refuses a secret with a character such as +
        # or /. Off, as before 1.10; a provider that does decode them can't take a secret
        # with % or +.
        encode_client_credentials=False,
        # default_timeout reaches every request Authlib makes to the identity
        # provider: metadata, JWKS, token exchange and UserInfo.
        client_kwargs={"scope": app.config["OIDC_SCOPES"], "code_challenge_method": "S256",
                       "default_timeout": IDP_TIMEOUT},
    )

    def oidc():
        return app.extensions["oidc_client"]

    # -- request helpers -------------------------------------------------------

    def user() -> str:
        return session["user"]

    def dav() -> DavClient:
        u = user()
        return DavClient(app.config["RADICALE_INTERNAL_URL"], u,
                         service.service_password(app.config["SERVICE_SECRET"], u))

    def prefs() -> UserSettings:
        if "prefs" not in g:
            g.prefs = store.get_settings(user())
        return g.prefs

    def tz() -> ZoneInfo:
        return _zone(prefs().timezone, app.config["DEFAULT_TIMEZONE"])

    def login_required(view):
        @functools.wraps(view)
        def wrapper(*args, **kwargs):
            if not session.get("user"):
                if request.method == "GET":
                    return redirect(url_for("index"))
                abort(401)
            return view(*args, **kwargs)
        return wrapper

    def collection_or_404(client: DavClient, collection_id: str):
        coll = client.get_collection(collection_id)
        if coll is None:
            abort(404)
        return coll

    @app.before_request
    def end_ended_sessions():
        # A session ends SESSION_MAX_AGE after sign-in, or when the user signs
        # out anywhere. Flask renews a permanent session's cookie on every
        # request, so PERMANENT_SESSION_LIFETIME alone never ends an active
        # session; the sign-in time does, so a user removed at the identity
        # provider loses the web app within that time.
        if "user" not in session:
            return
        since = session.get("since")
        age = time_now() - since if isinstance(since, int) else None
        # Signing out replaces the user's session key, which ends their other
        # sessions too, and any copy of the cookie.
        carried = session.get("key")
        current = store.session_key(session["user"])
        ended = (not isinstance(carried, str) or current is None
                 or not hmac.compare_digest(carried.encode(), current.encode()))
        if ended or age is None or not 0 <= age < SESSION_MAX_AGE.total_seconds():
            # Keep only Authlib's state, so a sign-in already under way
            # can finish. Everything else, flashed messages too, goes.
            for key in [k for k in session if not k.startswith("_state_")]:
                del session[key]

    @app.before_request
    def csrf_protect():
        if request.method == "POST":
            # Without a session there is nothing to check against: refuse
            # before reading the body, so anonymous requests can't make the
            # app parse a form.
            expected = session.get("csrf", "")
            if not expected:
                abort(400, "Your session expired. Go back, reload the page and try again.")
            # Browsers send forms with a length. A chunked body has none, and
            # Werkzeug would cut it at MAX_CONTENT_LENGTH instead of refusing it.
            if "Transfer-Encoding" in request.headers:
                abort(411)
            sent = request.form.get("csrf", "")
            # Compare bytes: compare_digest raises TypeError for a non-ASCII str.
            if not hmac.compare_digest(sent.encode(), expected.encode()):
                abort(400, "Your session expired. Go back, reload the page and try again.")

    @app.context_processor
    def template_globals():
        signed_in = bool(session.get("user"))
        return {
            "user": session.get("user"),
            "csrf": session.get("csrf", ""),
            "clock24": prefs().clock24 if signed_in else False,
            "site_name": app.config.get("SITE_NAME", "Radicale"),
        }

    app.add_template_filter(fmt_date, "date")
    app.add_template_filter(lambda v: fmt_clock(v, g.prefs.clock24 if "prefs" in g else False), "clock")

    @app.template_filter("ts")
    def ts(value: Optional[int]) -> str:
        if value is None:
            return "never"
        when = datetime.fromtimestamp(value, timezone.utc)
        if session.get("user"):
            when = when.astimezone(tz())
            return f"{fmt_date(when)} {fmt_clock(when, prefs().clock24)}"
        return f"{when:%Y-%m-%d %H:%M} UTC"

    @app.template_global()
    def when(e) -> str:
        return fmt_range(e.start, e.end, e.all_day, prefs().clock24)

    @app.template_global()
    def expiry(entry) -> str:
        """When an app password stops working, as the pages show it."""
        if entry.expires_at is None:
            return "Never"
        return "Expired" if entry.expired else ts(entry.expires_at)

    @app.template_global()
    def event_url(e, origin: Optional[str] = None, at: Optional[str] = None) -> str:
        """The event's page, with the view and position to go back to, if any."""
        start = e.start.isoformat()
        back: dict[str, Any] = {"from": origin, "at": at}  # "from" can't be a keyword
        return url_for("event", c=e.collection.id, i=e.item, start=start,
                       rid=e.rid or None, **back)

    @app.after_request
    def security_headers(resp: Response):
        resp.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; img-src 'self'; "
            "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.errorhandler(DavError)
    def dav_error(e: DavError):
        app.logger.error("calendar server error: %s", log_safe(str(e), 200))
        return render_template("error.html", title="Calendar server unavailable",
                               message="The calendar server didn't respond correctly. "
                                       "Try again in a moment."), 502

    @app.errorhandler(DavConflict)
    def dav_conflict(e: DavConflict):
        app.logger.warning("calendar write conflict: %s", log_safe(str(e), 200))
        return render_template("error.html", title="Changed on another device",
                               message="This item was changed or deleted on another device, so "
                                       "nothing was saved. Go back, reload the page and try "
                                       "again."), 409

    too_large = "That form was too large to send, so nothing was saved. Go back and try again."
    for code, title, fixed in ((400, "Bad request", None), (401, "Not signed in", None),
                               (403, "Access denied", None), (404, "Not found", None),
                               (411, "Bad request",
                                "Your browser sent the form in a way this site doesn't"
                                " accept, so nothing was saved. Go back and try again."),
                               (413, "Request too large", too_large)):
        def handler(e, code=code, title=title, fixed=fixed):
            msg = fixed or getattr(e, "description", "") or title
            if code == 413 and request.endpoint == "import_collection":
                msg = (f"That file is larger than {MAX_IMPORT_BYTES // 1024 // 1024} MiB, so "
                       "nothing was imported. Go back and choose a smaller one.")
            return render_template("error.html", title=title, message=msg), code
        app.register_error_handler(code, handler)

    # -- auth --------------------------------------------------------------------

    @app.get("/healthz")
    def healthz():
        return "ok"

    # A DAV client pointed at the web host looks here (RFC 6764): send it to Radicale.
    @app.route("/.well-known/caldav", methods=["GET", "HEAD", "PROPFIND"])
    @app.route("/.well-known/carddav", methods=["GET", "HEAD", "PROPFIND"])
    def well_known():
        if not app.config["RADICALE_URL"]:
            abort(404)
        return redirect(app.config["RADICALE_URL"], code=301)

    @app.get("/")
    def index():
        if session.get("user"):
            return redirect(url_for("calendar"))
        return render_template("login.html")

    def idp_timeout_page(e: requests.Timeout):
        app.logger.error("identity provider timed out: %s", e.__class__.__name__)
        return render_template("error.html", title="Sign-in timed out",
                               message="The identity provider didn't answer in time. "
                                       "Try again in a moment."), 504

    @app.get("/login")
    def login():
        try:
            return oidc().authorize_redirect(url_for("callback", _external=True))
        except requests.Timeout as e:
            return idp_timeout_page(e)

    @app.get("/callback")
    def callback():
        # Two ways a sign-in ends in the browser, not on the server: the identity
        # provider sent the user back with an error (they declined, say), or
        # there is no matching sign-in state (an old or reused link, another
        # browser). Errors from the token request itself, such as a wrong client
        # secret, are left to propagate so the operator sees them. A request to the
        # identity provider that times out gets its own error page.
        if request.args.get("error"):
            # Anyone can send this, so no bare quotes: see README.md, "Audit log".
            app.logger.warning('identity provider returned sign-in error "%s"',
                               log_safe(request.args["error"], 64))
            abort(400, "Sign-in didn't complete. Go back and sign in again.")
        try:
            token = oidc().authorize_access_token()  # validates state, nonce, PKCE, id_token
        except MismatchingStateError:
            app.logger.warning("sign-in callback without a matching sign-in state")
            abort(400, "Sign-in didn't complete. Go back and sign in again.")
        except requests.Timeout as e:
            return idp_timeout_page(e)
        # Authlib puts the ID token's claims here once it has verified them, which
        # it does when an ID token came back for an "openid" scope. (Without an ID
        # token, a "userinfo" member of the token response passes through as is.)
        claims = dict(token.get("userinfo") or {})
        needs_more = (app.config["USERNAME_CLAIM"] not in claims or
                      (app.config["ALLOWED_GROUPS"] and app.config["GROUPS_CLAIM"] not in claims))
        if needs_more:
            # Authlib 1.10 and later compare the subjects too, but raise. Leave out the ID
            # token's claims, so that only the check below does it, on every version.
            bearer = {k: v for k, v in token.items() if k != "userinfo"}
            try:
                info = oidc().userinfo(token=bearer)
            except requests.Timeout as e:
                return idp_timeout_page(e)
            # OIDC Core 5.3.2: a UserInfo response about anyone other than the
            # ID token's subject must not be used.
            if "userinfo" in token and (claims.get("sub") is None
                                        or info.get("sub") != claims["sub"]):
                app.logger.warning("UserInfo subject doesn't match the ID token's; sign-in refused")
                abort(403, "Your sign-in couldn't be verified. Sign in again, and ask the "
                           "administrator if it keeps happening.")
            claims.update(info)
        username = username_from_claims(claims, app.config)
        if not username:
            # Only this claim, never the whole set of claims.
            claimed = claims.get(app.config["USERNAME_CLAIM"])
            audit("sign-in-refused", claimed if isinstance(claimed, str) else "")
            abort(403, "Your account isn't allowed to use this calendar.")
        session.clear()
        session.permanent = True
        session["user"] = username
        session["since"] = time_now()
        session["key"] = store.session_key(username, create=True)
        session["csrf"] = secrets.token_urlsafe(32)
        audit("sign-in", username)
        return redirect(url_for("calendar"))

    @app.post("/logout")
    def logout():
        if session.get("user"):
            store.end_sessions(user())
            audit("sign-out", user())
        session.clear()
        return redirect(url_for("index"))

    # -- calendar views ------------------------------------------------------------

    @app.get("/collections.css")
    @login_required
    def collections_css():
        lines = [f".{c.css}{{--cal:{c.color}}}" for c in dav().list_collections()]
        return Response("\n".join(lines) + "\n", mimetype="text/css")

    def _load_events(client: DavClient, colls, start: datetime, end: datetime,
                     skipped: calview.Skipped, match: Optional[str] = None):
        fetched = [(c, client.events(c, start, end)) for c in colls]
        events = []
        zone = tz()
        # After fetching: Radicale's time doesn't count against the page.
        with calview.expansion_turn() as deadline:
            for c, items in fetched:
                events += calview.expand_events(items, c, start, end, zone, deadline, skipped,
                                                match)
        return events

    @app.get("/calendar")
    @login_required
    def calendar():
        zone = tz()
        today = datetime.now(zone).date()
        year, month = _month_arg(request.args.get("month", "")) or (today.year, today.month)
        week_start = prefs().week_start
        grid_start, grid_end = calview.month_bounds(year, month, week_start)
        client = dav()
        colls = client.list_collections()
        cals = [c for c in colls if c.events]
        hidden = store.hidden_calendars(user())
        skipped = calview.Skipped()
        events = _load_events(client, [c for c in cals if c.id not in hidden],
                              datetime.combine(grid_start, time(), zone),
                              datetime.combine(grid_end, time(), zone), skipped)
        prev_m = date(year, month, 1) - timedelta(days=1)
        next_m = date(year, month, 28) + timedelta(days=7)
        month_at = f"{year:04d}-{month:02d}"
        return render_template(
            "calendar_month.html", nav="calendar", calendars=cals, hidden=hidden,
            legend_from="month", legend_at=month_at,
            weeks=calview.build_month(year, month, week_start, events, today, skipped),
            skipped=skipped,
            headers=calview.weekday_headers(week_start),
            title=f"{date(year, month, 1):%B %Y}",
            month_at=month_at,
            # None, which url_for() leaves out, opens the agenda at today.
            agenda_start=(None if (year, month) == (today.year, today.month)
                          else date(year, month, 1).isoformat()),
            prev=f"{prev_m:%Y-%m}", next=f"{next_m:%Y-%m}")

    @app.get("/agenda")
    @login_required
    def agenda():
        zone = tz()
        today = datetime.now(zone).date()
        first = edits.day_arg(request.args.get("start", "")) or today
        last = first + timedelta(days=59)
        client = dav()
        cals = [c for c in client.list_collections() if c.events]
        hidden = store.hidden_calendars(user())
        skipped = calview.Skipped()
        events = _load_events(client, [c for c in cals if c.id not in hidden],
                              datetime.combine(first, time(), zone),
                              datetime.combine(last + timedelta(days=1), time(), zone), skipped)
        return render_template(
            "calendar_agenda.html", nav="calendar", calendars=cals, hidden=hidden,
            legend_from="agenda", legend_at=first.isoformat(),
            days=calview.agenda(events, first, last, skipped), skipped=skipped,
            first=first, last=last, today=today,
            prev=(first - timedelta(days=60)).isoformat(),
            next=(last + timedelta(days=1)).isoformat())

    @app.post("/calendar/visibility")
    @login_required
    def set_visibility():
        # Change only what the form listed: a calendar it didn't, such as one created
        # since the page was loaded, stays hidden or visible as it was. Ids of
        # calendars the user doesn't have are dropped.
        listed = set(request.form.getlist("listed"))
        unchecked = listed - set(request.form.getlist("show"))
        current = {c.id for c in dav().list_collections() if c.events}
        unlisted = store.hidden_calendars(user()) - listed
        store.set_hidden_calendars(user(), current & (unchecked | unlisted))
        back, _ = _back_url(request.form.get("from", ""), request.form.get("at", ""),
                            datetime.now(tz()).date())
        return redirect(back)

    @app.get("/event")
    @login_required
    def event():
        client = dav()
        coll = collection_or_404(client, request.args.get("c", ""))
        item = request.args.get("i", "")
        try:
            ics = client.get_item(coll, item)
        except (ValueError, DavNotFound):
            abort(404)
        zone = tz()
        with calview.expansion_turn():
            detail = calview.event_detail(ics, zone, request.args.get("start"),
                                          request.args.get("rid"))
        if detail is None:
            abort(404)
        origin, at = request.args.get("from", ""), request.args.get("at", "")
        back, back_label = _back_url(origin, at, detail.start)
        edit_url = delete_url = None
        if coll.events:
            query: dict[str, Any] = _origin_args(origin, at)  # "from" can't be a keyword
            delete_url = url_for("confirm_delete_event", c=coll.id, i=item, **query)
            if detail.editable:
                edit_url = url_for("edit_event", c=coll.id, i=item, **query)
        return render_template("event.html", nav="calendar", e=detail, coll=coll,
                               back=back, back_label=back_label, edit_url=edit_url,
                               delete_url=delete_url,
                               when_text=fmt_range(detail.start, detail.end, detail.all_day,
                                                   prefs().clock24))

    def _event_form(colls: list[Collection], values: Mapping[str, str], zone: str,
                    error: str = "", status: int = 200):
        """The form for a new event holding ``values``, its times read in ``zone``."""
        day = edits.day_arg(values.get("start_date", "")) or datetime.now(tz()).date()
        back, back_label = _back_url(values.get("from", ""), values.get("at", ""), day)
        hidden = store.hidden_calendars(user())
        # Shown ones first: the first is preselected, and month and agenda would leave
        # out an event in a hidden one.
        calendars = sorted((c for c in colls if c.events), key=lambda c: c.id in hidden)
        return render_template(
            "event_form.html", nav="calendar", calendars=calendars, hidden=hidden,
            values=values, zone=zone, error=error, back=back, back_label=back_label,
            event=None, too_long=(), date_limits=True,
            max_text=edits.MAX_SHORT_TEXT, max_description=edits.MAX_DESCRIPTION), status

    @app.get("/event/new")
    @login_required
    def new_event():
        zone = tz()
        day = edits.day_arg(request.args.get("date", "")) or datetime.now(zone).date()
        values = {"start_date": day.isoformat(), "start_time": "09:00",
                  "end_date": day.isoformat(), "end_time": "10:00",
                  "from": request.args.get("from", ""), "at": request.args.get("at", "")}
        return _event_form(dav().list_collections(), values, str(zone))

    @app.post("/event/new")
    @login_required
    def create_event():
        client = dav()
        coll = collection_or_404(client, request.form.get("c", ""))
        if not coll.events:
            abort(404)
        zone = request.form.get("tz", "")
        if zone not in timezones:
            zone = str(tz())  # for the form to come back with; this one is refused
        try:
            data = edits.parse_event_form(request.form, timezones)
        except edits.FormError as e:
            return _event_form(client.list_collections(), request.form, zone, str(e), 400)
        vtimezone = ""
        if data.tzid:
            with calview.expansion_turn():
                vtimezone = calview.vtimezone(cast(datetime, data.start),
                                              cast(datetime, data.end))
        uid = str(uuid.uuid4())
        item = uid + ".ics"
        ics = edits.new_event_ics(data, uid, datetime.now(timezone.utc), vtimezone)
        try:
            client.put_item(coll, item, ics)
        except DavConflict as e:
            # The 409 page speaks of a change on another device, which this isn't.
            app.logger.warning("calendar write conflict: %s", log_safe(str(e), 200))
            return _event_form(client.list_collections(), request.form, zone,
                               "Nothing was saved, because the calendar already has an item "
                               "with the new event's name. Press Save to try again.", 409)
        audit("event-create", user(), collection=coll.id, item=item)
        flash("Event created.")
        if request.form.get("from") == "agenda":
            return redirect(url_for("agenda", start=f"{data.start:%Y-%m-%d}"))
        return redirect(url_for("calendar", month=f"{data.start:%Y-%m}"))

    def _edit_form(coll: Collection, item: str, etag: str, current: edits.CurrentEvent,
                   values: Mapping[str, str], zone: str, error: str = "", status: int = 200):
        """The form for an existing event holding ``values``, its times read in
        ``zone``."""
        back, back_label = _back_url(values.get("from", ""), values.get("at", ""),
                                     current.start)
        starts = fmt_date(current.start) + (
            " · all day" if current.all_day
            else " · " + fmt_clock(current.start, prefs().clock24))
        shown = current.fields()
        return render_template(
            "event_form.html", nav="calendar", event=current, coll=coll, item=item, etag=etag,
            values=values, zone=zone, error=error, back=back, back_label=back_label,
            starts=starts, too_long=current.too_long,
            # A browser would refuse to send the form for a stored date outside them.
            date_limits=all(edits.day_arg(shown[k]) for k in ("start_date", "end_date")),
            max_text=edits.MAX_SHORT_TEXT, max_description=edits.MAX_DESCRIPTION), status

    @app.get("/event/edit")
    @login_required
    def edit_event():
        client = dav()
        coll = collection_or_404(client, request.args.get("c", ""))
        if not coll.events:
            abort(404)
        item = request.args.get("i", "")
        try:
            ics, etag = client.get_item_with_etag(coll, item)
        except (ValueError, DavNotFound):
            abort(404)
        zone = tz()
        with calview.expansion_turn():
            current = calview.event_to_edit(ics, zone)
        if current is None:
            abort(404)
        values = {**current.fields(),
                  "from": request.args.get("from", ""), "at": request.args.get("at", "")}
        return _edit_form(coll, item, etag, current, values, str(zone))

    @app.post("/event/edit")
    @login_required
    def update_event():
        client = dav()
        coll = collection_or_404(client, request.form.get("c", ""))
        if not coll.events:
            abort(404)
        item, ics, etag = _item_form(client, coll)
        name = request.form.get("tz", "")
        zone = ZoneInfo(name) if name in timezones else tz()
        changed, error = None, ""
        with calview.expansion_turn():
            current = calview.event_to_edit(ics, zone)
            if current is not None:
                try:
                    if name not in timezones:
                        raise edits.FormError("Unknown timezone.")
                    changed = edits.edit_event(ics, current, request.form, zone,
                                               datetime.now(timezone.utc), calview.vtimezone)
                except edits.FormError as e:
                    error = str(e)
                except (ValueError, OverflowError, RecursionError) as e:
                    app.logger.warning("can't change event: %s", log_safe(str(e), 200))
                    error = "This event can't be changed here. Use your calendar app."
        if current is None:
            abort(404)
        if error:
            return _edit_form(coll, item, etag, current, request.form, str(zone), error, 400)
        if changed is None:
            flash("No changes.")
        else:
            client.put_item(coll, item, changed, etag)  # refused if it changed since the read
            audit("event-update", user(), collection=coll.id, item=item)
            flash("Event saved.")
        back, _ = _back_url(request.form.get("from", ""), request.form.get("at", ""),
                            current.start)
        return redirect(back)

    @app.get("/event/delete")
    @login_required
    def confirm_delete_event():
        client = dav()
        coll = collection_or_404(client, request.args.get("c", ""))
        if not coll.events:
            abort(404)
        item = request.args.get("i", "")
        try:
            ics, etag = client.get_item_with_etag(coll, item)
        except (ValueError, DavNotFound):
            abort(404)
        zone = tz()
        with calview.expansion_turn():
            detail = calview.event_detail(ics, zone)
        if detail is None:
            abort(404)
        origin, at = request.args.get("from", ""), request.args.get("at", "")
        back, back_label = _back_url(origin, at, detail.start)
        return render_template("event_delete.html", nav="calendar", e=detail, coll=coll,
                               item=item, etag=etag, origin=_origin_args(origin, at),
                               back=back, back_label=back_label,
                               when_text=fmt_range(detail.start, detail.end, detail.all_day,
                                                   prefs().clock24))

    @app.post("/event/delete")
    @login_required
    def delete_event():
        client = dav()
        coll = collection_or_404(client, request.form.get("c", ""))
        if not coll.events:
            abort(404)
        item, ics, etag = _item_form(client, coll)
        zone = tz()
        with calview.expansion_turn():
            detail = calview.event_detail(ics, zone)
        if detail is None:
            abort(404)
        client.delete_item(coll, item, etag)  # refused if it changed since the read
        audit("event-delete", user(), collection=coll.id, item=item)
        flash("Event deleted.")
        back, _ = _back_url(request.form.get("from", ""), request.form.get("at", ""),
                            detail.start)
        return redirect(back)

    @app.get("/tasks")
    @login_required
    def tasks():
        zone = tz()
        now = datetime.now(zone)
        client = dav()
        fetched = []
        for c in client.list_collections():
            if c.tasks:
                etags: dict[str, str] = {}
                fetched.append((c, client.todos(c, etags), etags))
        skipped = calview.Skipped()
        lists = []
        with calview.expansion_turn() as deadline:  # after fetching, as for events
            for c, todos, etags in fetched:
                items = calview.parse_tasks(todos, zone, now, deadline, skipped)
                lists.append((c, [t for t in items if not t.completed],
                              [t for t in items if t.completed], etags))
        return render_template("tasks.html", nav="tasks", lists=lists, skipped=skipped)

    @app.get("/search")
    @login_required
    def search():
        q = request.args.get("q", "").strip()[:MAX_SEARCH_TEXT]
        zone = tz()
        today = datetime.now(zone).date()
        first, last = today - SEARCH_BACK, today + SEARCH_AHEAD
        skipped = calview.Skipped()
        results: list[calview.Event] = []
        left_out = 0
        if q:
            client = dav()
            # Hidden calendars too: hiding one only tidies the month and agenda.
            cals = [c for c in client.list_collections() if c.events]
            events = _load_events(client, cals, datetime.combine(first, time(), zone),
                                  datetime.combine(last + timedelta(days=1), time(), zone),
                                  skipped, match=q)
            results, left_out = calview.search_results(events, today, MAX_SEARCH_RESULTS)
        return render_template("search.html", nav="search", q=q, q_max=MAX_SEARCH_TEXT,
                               first=first, last=last, results=results, left_out=left_out,
                               skipped=skipped)

    def _item_form(client: DavClient, coll: Collection) -> tuple[str, str, str]:
        """(item name, its text, its ETag) for a form that changes an item of coll.

        DavConflict if the item is gone or is no longer the version the form was
        made from.
        """
        item = request.form.get("i", "")
        etag = request.form.get("etag", "")
        if not ETAG_RE.fullmatch(etag):
            abort(400, "That form was incomplete, so nothing was saved. "
                       "Go back, reload the page and try again.")
        try:
            ics, current = client.get_item_with_etag(coll, item)
        except ValueError:
            abort(404)
        except DavNotFound as e:
            raise DavConflict(str(e), status=404) from e
        if current != etag:
            raise DavConflict(f"{coll.href}{item} is not the version the form was made from")
        return item, ics, etag

    def _change_task(change: Callable[[str, datetime, Optional[edits.Occurrence]], str],
                     action: str, done: str):
        client = dav()
        coll = collection_or_404(client, request.form.get("c", ""))
        if not coll.tasks:
            abort(404)
        item, ics, etag = _item_form(client, coll)
        zone = tz()
        try:
            # Of a repeating task, only the occurrence its row showed is changed.
            with calview.expansion_turn() as deadline:
                occurrence = calview.task_occurrence(item, ics, zone, datetime.now(zone),
                                                     deadline)
                # The item can be the same and show another occurrence, say after a
                # change of time zone.
                if occurrence is not None and occurrence.rid != request.form.get("rid", ""):
                    raise DavConflict(f"{coll.href}{item} now shows another occurrence")
                changed = change(ics, datetime.now(timezone.utc), occurrence)
        except LookupError:
            abort(404)
        except edits.NotEditable:
            abort(400, "This repeating task can't be changed here. Use your tasks app.")
        client.put_item(coll, item, changed, etag)  # refused if it changed since the read
        audit(action, user(), collection=coll.id, item=item)
        flash(done)
        return redirect(url_for("tasks"))

    @app.post("/tasks/complete")
    @login_required
    def complete_task():
        return _change_task(edits.complete_task, "task-complete", "Marked done.")

    @app.post("/tasks/reopen")
    @login_required
    def reopen_task():
        return _change_task(edits.reopen_task, "task-reopen", "Reopened.")

    # -- settings -------------------------------------------------------------------

    @app.get("/settings")
    @login_required
    def settings():
        return render_template(
            "settings.html", nav="settings", collections=dav().list_collections(),
            entries=store.list(user()), prefs=prefs(), timezones=timezones,
            current_tz=str(tz()), label_max=MAX_LABEL_LEN, name_max=MAX_COLLECTION_NAME,
            import_mib=MAX_IMPORT_BYTES // 1024 // 1024, import_entries=MAX_IMPORT_ENTRIES,
            **_setup_vars(app.config["RADICALE_URL"]))

    def _form_name(current: str = "") -> Optional[str]:
        """The submitted collection name, or None to leave ``current`` as it is stored."""
        name = " ".join(request.form.get("name", "").split())
        if not name or len(name) > MAX_COLLECTION_NAME:
            abort(400, f"Name must be 1–{MAX_COLLECTION_NAME} characters.")
        if icaledit.has_control_chars(name):  # tabs and line breaks are already spaces
            # The edit form sends the stored name back, and another client or an earlier
            # version may have stored one of these. Don't make that block a color change.
            if name == " ".join(current.split()):
                return None
            abort(400, "Names can't contain control characters.")
        return name

    @app.post("/settings/collections")
    @login_required
    def create_collection():
        kind = request.form.get("kind", "")
        if kind not in KINDS:
            abort(400, "Unknown collection type.")
        # Never None: that means "same as current", and here an empty name is refused first.
        name = cast(str, _form_name())
        cid = dav().create_collection(kind, name, request.form.get("color", ""))
        audit("collection-create", user(), id=cid, kind=kind, name=name)
        flash(f"Created “{name}”.")
        return redirect(url_for("settings"))

    @app.post("/settings/import")
    @login_required
    def import_collection():
        # Never None, as for a new collection.
        name = cast(str, _form_name())
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            abort(400, "Choose a file to import.")
        data = upload.stream.read(MAX_IMPORT_BYTES + 1)
        if len(data) > MAX_IMPORT_BYTES:
            abort(413)
        # Some programs write a byte order mark, which Radicale refuses.
        data = data.removeprefix(codecs.BOM_UTF8)
        events, tasks = _import_components(data)
        client = dav()
        if not _IMPORT_LOCK.acquire(blocking=False):
            return render_template(
                "error.html", title="Import busy",
                message="Another import is running. Try again in a few minutes."), 503
        try:
            try:
                coll = client.import_collection(data, events, tasks)
            except DavTimeout as e:
                app.logger.error("calendar server error: %s", log_safe(str(e), 200))
                return render_template(
                    "error.html", title="The import is taking too long",
                    message="The calendar server hasn't finished reading the file, and may "
                            "still be loading it. Check the list in Settings in a few minutes "
                            "before you try again. If it turns up there, it may not have the "
                            "name and color you chose."), 504
            except DavError as e:
                # Radicale answers 412 or 413 for what is over its own size limits.
                if e.status not in (400, 403, 409, 412, 413, 415):
                    raise
                app.logger.warning("calendar server refused an import: %s",
                                   log_safe(str(e), 200))
                abort(400, "The calendar server could not read that file, so nothing was "
                           "imported." if e.status not in (412, 413) else
                           "That file, or one entry in it, is larger than the calendar server "
                           "accepts, so nothing was imported.")
            try:
                # Another import can have Radicale's storage locked, so wait as long.
                client.update_collection(coll, name, request.form.get("color"),
                                         components=True, timeout=IMPORT_TIMEOUT)
            except DavError as e:
                # Leave nothing half made. The DELETE may meet the same lock.
                try:
                    client.delete_collection(coll, timeout=IMPORT_TIMEOUT)
                except DavError as failed:
                    app.logger.error("calendar server error: %s; removing the new collection "
                                     "failed: %s", log_safe(str(e), 200),
                                     log_safe(str(failed), 200))
                    return render_template(
                        "error.html", title="The import didn't finish",
                        message="The calendar server couldn't finish the import or undo it. "
                                "Check the list in Settings in a few minutes before you try "
                                "again. The new one may be there without the name and color "
                                "you chose."), 502
                raise
        finally:
            _IMPORT_LOCK.release()
        audit("collection-import", user(), id=coll.id, name=name)
        flash(f"Imported “{name}”.")
        return redirect(url_for("settings"))

    @app.get("/settings/collections/<collection_id>")
    @login_required
    def edit_collection(collection_id: str):
        coll = collection_or_404(dav(), collection_id)
        return render_template("collection_edit.html", nav="settings", coll=coll,
                               name_max=MAX_COLLECTION_NAME)

    @app.post("/settings/collections/<collection_id>")
    @login_required
    def update_collection(collection_id: str):
        client = dav()
        coll = collection_or_404(client, collection_id)
        name = _form_name(coll.name)
        client.update_collection(coll, name, request.form.get("color"))
        if name is not None and name != coll.name:
            audit("collection-rename", user(), id=coll.id, name=name)
        flash(f"Saved “{name or coll.name}”.")
        return redirect(url_for("settings"))

    @app.get("/settings/collections/<collection_id>/delete")
    @login_required
    def confirm_delete_collection(collection_id: str):
        coll = collection_or_404(dav(), collection_id)
        return render_template("collection_delete.html", nav="settings", coll=coll)

    @app.post("/settings/collections/<collection_id>/delete")
    @login_required
    def delete_collection(collection_id: str):
        client = dav()
        coll = collection_or_404(client, collection_id)
        # A browser shows a run of whitespace as one space, so compare both that way.
        typed = " ".join(request.form.get("confirm_name", "").split())
        if typed != " ".join(coll.name.split()):
            flash("The name you typed didn't match, so nothing was deleted.", "error")
            return redirect(url_for("confirm_delete_collection", collection_id=collection_id))
        client.delete_collection(coll)
        audit("collection-delete", user(), id=coll.id, name=coll.name)
        flash(f"Deleted “{coll.name}”.")
        return redirect(url_for("settings"))

    @app.get("/settings/collections/<collection_id>/export")
    @login_required
    def export_collection(collection_id: str):
        client = dav()
        coll = collection_or_404(client, collection_id)
        stem, suffix, mimetype = (("contacts", "vcf", "text/vcard") if coll.contacts
                                  else ("calendar", "ics", "text/calendar"))
        # A fixed pattern: no name that a user or a device chose goes into a header.
        filename = f"{stem}-{datetime.now(tz()).date().isoformat()}.{suffix}"
        try:
            data = client.export_collection(coll)
        except DavNotFound:  # deleted since it was looked up
            abort(404)
        return Response(data,
                        content_type=f"{mimetype}; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    def keeps_from_writing(password: str) -> bool:
        """Whether Radicale accepts this read-only password and grants it no write
        privilege on the user's home."""
        # With the service credential first: a user's first request creates their home.
        dav().list_collections()
        try:
            client = DavClient(app.config["RADICALE_INTERNAL_URL"], user(), password)
            if not client.can_write():
                return True
            app.logger.error("the calendar server lets a read-only app password write")
        except DavError as e:
            app.logger.error("can't check a read-only app password: %s", log_safe(str(e), 200))
        return False

    @app.post("/settings/app-passwords")
    @login_required
    def create_app_password():
        expires = request.form.get("expires", "")
        if expires not in EXPIRY_CHOICES:
            abort(400, "Unknown expiry choice.")
        days = EXPIRY_CHOICES[expires]
        read_only = "read_only" in request.form
        try:
            entry, password = store.create(user(), request.form.get("label", ""), days,
                                           read_only=read_only)
        except ValueError as e:
            abort(400, str(e))
        current = store.session_key(user())
        if current is None or not hmac.compare_digest(current.encode(), session["key"].encode()):
            # Signed out everywhere (sign-out elsewhere, revoke-user, or the
            # key removed) while this request ran.
            store.revoke(entry.id)
            abort(400, "Your session expired. Go back, reload the page and try again.")
        if read_only:
            enforced = usable = False
            try:
                enforced = keeps_from_writing(password)
                if enforced:
                    store.clear_last_used(entry.id)  # the check isn't a sync
                    usable = True
            finally:
                if not usable:  # also after an error: the user never sees it
                    store.revoke(entry.id)
            if not enforced:
                return render_template(
                    "error.html", title="No read-only password",
                    message="This server couldn't confirm that it enforces read-only "
                            "passwords, so none was created. Ask the administrator to check "
                            "the server's configuration and logs."), 502
        audit("app-password-create", user(), id=entry.id, label=entry.label,
              expires_days="never" if days is None else str(days))
        return render_template("created.html", nav="settings", entry=entry, password=password,
                               **_setup_vars(app.config["RADICALE_URL"]))

    @app.get("/settings/app-passwords/<entry_id>/revoke")
    @login_required
    def confirm_revoke_app_password(entry_id: str):
        # Only the user's active entries: another user's id or a revoked one is a 404.
        entry = next((e for e in store.list(user()) if e.id == entry_id), None)
        if entry is None:
            abort(404)
        return render_template("revoke_confirm.html", nav="settings", entry=entry)

    @app.post("/settings/app-passwords/<entry_id>/revoke")
    @login_required
    def revoke_app_password(entry_id: str):
        if store.revoke(entry_id, username=user()):
            audit("app-password-revoke", user(), id=entry_id)
            flash("App password revoked. That device will stop syncing.")
        return redirect(url_for("settings"))

    @app.post("/settings/preferences")
    @login_required
    def save_preferences():
        zone = request.form.get("timezone", "")
        if zone not in timezones:
            abort(400, "Unknown timezone.")
        try:
            week_start = int(request.form.get("week_start", "6"))
        except ValueError:
            abort(400, "Invalid week start.")
        if week_start not in (0, 5, 6):
            abort(400, "Invalid week start.")
        store.save_settings(user(), UserSettings(zone, week_start,
                                                 request.form.get("clock") == "24"))
        flash("Preferences saved.")
        return redirect(url_for("settings"))

    return app
