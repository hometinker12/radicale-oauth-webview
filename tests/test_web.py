"""The web app end to end, against a real Radicale (OIDC is mocked)."""

import base64
import codecs
import difflib
import html
import http.server
import io
import ipaddress
import json
import logging
import os
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import date, datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

import dateutil.tz
import pytest
import radicale.item
import requests
import yaml
from authlib.integrations.base_client.errors import OAuthError
from flask import Request
from werkzeug.test import EnvironBuilder, run_wsgi_app

from radicale_oauth_webview.web import calview, create_app, fmt_clock, icaledit, username_from_claims
from radicale_oauth_webview.web.dav import (DavClient, DavConflict, DavError, DavNotFound,
                                            clean_color)
from radicale_oauth_webview import service, web
from radicale_oauth_webview import store as store_mod
from radicale_oauth_webview.cli import main as cli_main
from radicale_oauth_webview.store import Store, UserSettings

BASE_CFG = {
    "SECRET_KEY": "k" * 40,
    "SERVICE_SECRET": "s" * 40,
    "OIDC_ISSUER": "https://idp.invalid/",
    "OIDC_CLIENT_ID": "calendar",
    "OIDC_CLIENT_SECRET": "x",
    "OIDC_SCOPES": "openid profile email",
    "USERNAME_CLAIM": "preferred_username",
    "GROUPS_CLAIM": "groups",
    "ALLOWED_GROUPS": set(),
    "LOWERCASE_USERNAMES": True,
    "RADICALE_URL": "https://dav.example.com/",
    "DEFAULT_TIMEZONE": "America/New_York",
    "SESSION_COOKIE_SECURE": False,
    "SITE_NAME": "Test Calendar",
    "TESTING": True,
}


def _app_for(radicale_server):
    application = create_app({**BASE_CFG, "DB_PATH": radicale_server["db"],
                              "RADICALE_INTERNAL_URL": radicale_server["url"],
                              "SERVICE_SECRET": radicale_server["secret"]})
    application.test_store = radicale_server["store"]
    application.radicale = radicale_server
    return application


@pytest.fixture
def app(radicale_server):
    return _app_for(radicale_server)


def test_short_secret_key_is_refused(tmp_path):
    cfg = {**BASE_CFG, "DB_PATH": str(tmp_path / "a.db"),
           "RADICALE_INTERNAL_URL": "http://192.0.2.1:5232"}
    with pytest.raises(RuntimeError, match="WEB_SECRET_KEY must be at least 32 characters"):
        create_app({**cfg, "SECRET_KEY": "k" * 31})
    assert create_app({**cfg, "SECRET_KEY": "k" * 32}).secret_key == "k" * 32


def test_short_secret_key_from_environment_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("RADICALE_APPPASS_SERVICE_SECRET", "s" * 40)
    monkeypatch.setenv("OIDC_ISSUER", "https://idp.invalid/")
    monkeypatch.setenv("OIDC_CLIENT_ID", "calendar")
    monkeypatch.setenv("RADICALE_APPPASS_DB", str(tmp_path / "a.db"))
    # Surrounding whitespace, such as a stray space or CR in web.env, doesn't count.
    monkeypatch.setenv("WEB_SECRET_KEY", "k" * 31 + " \r")
    with pytest.raises(RuntimeError, match="WEB_SECRET_KEY must be at least 32 characters"):
        create_app()
    monkeypatch.setenv("WEB_SECRET_KEY", " " + "k" * 40 + "\n")
    assert create_app().secret_key == "k" * 40


def test_secret_key_that_is_not_utf8_is_refused(tmp_path):
    cfg = {**BASE_CFG, "DB_PATH": str(tmp_path / "a.db"),
           "RADICALE_INTERNAL_URL": "http://192.0.2.1:5232"}
    with pytest.raises(RuntimeError, match="WEB_SECRET_KEY must be valid UTF-8"):
        create_app({**cfg, "SECRET_KEY": "k" * 40 + "\udc80"})
    # A key outside ASCII still signs a session cookie.
    c = create_app({**cfg, "SECRET_KEY": "\u00e9" * 40}).test_client()
    with c.session_transaction() as s:
        s["csrf"] = "tok"
    with c.session_transaction() as s:
        assert s["csrf"] == "tok"


def test_service_secret_that_is_not_utf8_is_refused(tmp_path):
    cfg = {**BASE_CFG, "DB_PATH": str(tmp_path / "a.db"),
           "RADICALE_INTERNAL_URL": "http://192.0.2.1:5232"}
    with pytest.raises(RuntimeError, match="SERVICE_SECRET must be valid UTF-8"):
        create_app({**cfg, "SERVICE_SECRET": "s" * 40 + "\udc80"})
    assert create_app({**cfg, "SERVICE_SECRET": "\u00e9" * 40})


def signed_in(app, user="alice"):
    c = app.test_client()
    with c.session_transaction() as s:
        s["user"] = user
        s["since"] = int(time.time())
        s["key"] = app.test_store.session_key(user, create=True)
        s["csrf"] = "tok"
    return c


def dav_for(app, user="alice"):
    r = app.radicale
    return DavClient(r["url"], user, service.service_password(r["secret"], user))


def make_calendar(c, name="Home", kind="calendar", color="#ff0000"):
    r = c.post("/settings/collections", data={"csrf": "tok", "kind": kind, "name": name, "color": color})
    assert r.status_code == 302


def import_file(c, data, name="Imported", filename="a.ics", color="#00ff00"):
    if isinstance(data, str):
        data = data.encode()
    return c.post("/settings/import", data={"csrf": "tok", "name": name, "color": color,
                                            "file": (io.BytesIO(data), filename)})


def ics_file(*components):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:test\r\nX-WR-CALNAME:From the file\r\n"
            + "".join(components) + "END:VCALENDAR\r\n")


def vevent(uid, extra=""):
    return (f"BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:20260101T000000Z\r\nSUMMARY:Event {uid}\r\n"
            f"DTSTART:20260301T100000Z\r\n{extra}END:VEVENT\r\n")


def vtodo(uid):
    return (f"BEGIN:VTODO\r\nUID:{uid}\r\nDTSTAMP:20260101T000000Z\r\nSUMMARY:Task {uid}\r\n"
            "END:VTODO\r\n")


def vcard(uid):
    return f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:Person {uid}\r\nN:P;;;;\r\nEND:VCARD\r\n"


# -- sign-in -----------------------------------------------------------------

def test_anonymous_redirected_to_login(app):
    c = app.test_client()
    assert b"Sign in" in c.get("/").data
    assert c.get("/calendar").status_code == 302
    r = c.get("/settings/collections/anything/export")
    assert r.status_code == 302 and r.headers["Location"] == "/"
    r = c.get("/search?q=dentist")
    assert r.status_code == 302 and r.headers["Location"] == "/"
    assert c.post("/settings/collections", data={"csrf": "tok"}).status_code == 400


def test_callback_sets_session_and_lands_on_calendar(app, monkeypatch):
    monkeypatch.setattr(app.extensions["oidc_client"], "authorize_access_token",
                        lambda: {"userinfo": {"preferred_username": "Alice"}})
    c = app.test_client()
    r = c.get("/callback")
    assert r.status_code == 302 and r.headers["Location"].endswith("/calendar")
    with c.session_transaction() as s:
        assert s["user"] == "alice" and len(s["csrf"]) > 20
        assert abs(s["since"] - time.time()) < 60
    assert c.get("/calendar").status_code == 200


@pytest.mark.parametrize("query", [
    "error=access_denied&error_description=The+user+declined&state=x",  # declined at the IdP
    "code=abc&state=nothing-pending",  # no sign-in under way in this browser
])
def test_callback_that_cannot_complete_shows_an_error_page(app, query):
    c = app.test_client()
    r = c.get(f"/callback?{query}")
    assert r.status_code == 400 and b"Sign-in didn&#39;t complete" in r.data
    with c.session_transaction() as s:
        assert "user" not in s
    assert c.get("/calendar").status_code == 302


def test_callback_error_from_identity_provider_is_logged_on_one_short_line(app, caplog):
    # The error code comes from the request, so it must not be able to forge log lines.
    r = app.test_client().get("/callback?error=bad%0AFAKE+LOG+LINE" + "x" * 200)
    assert r.status_code == 400
    [record] = [rec for rec in caplog.records if "sign-in error" in rec.getMessage()]
    line = record.getMessage()
    assert "\n" not in line and "FAKE LOG LINE" in line and "x" * 60 not in line


def test_callback_error_cannot_copy_an_audit_line(app, caplog):
    forged = 'INFO in __init__: audit action=sign-in user="alice"'
    assert app.test_client().get("/callback", query_string={"error": forged}).status_code == 400
    assert 'user="alice"' not in caplog.text
    assert r"user=\x22alice\x22" in caplog.text  # logged, with its quotes escaped


@pytest.mark.parametrize("error", [OAuthError(error="invalid_client"),  # e.g. a wrong secret
                                   requests.ConnectionError("identity provider down")])
def test_callback_lets_token_request_failures_through(app, monkeypatch, error):
    # A server-side failure must reach the operator, not look like the user's mistake.
    def fail():
        raise error
    monkeypatch.setattr(app.extensions["oidc_client"], "authorize_access_token", fail)
    c = app.test_client()
    with pytest.raises(type(error)):
        c.get("/callback?code=abc&state=x")
    with c.session_transaction() as s:
        assert "user" not in s


@pytest.fixture
def silent_idp():
    """An identity provider that accepts connections and never answers.

    It drops each connection after 5 s, so a client without a timeout fails the
    test with a connection error instead of hanging the suite."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    held = []
    timers = []

    def accept():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            held.append(conn)
            timer = threading.Timer(5, conn.close)
            timer.daemon = True
            timers.append(timer)
            timer.start()

    threading.Thread(target=accept, daemon=True).start()
    yield f"http://127.0.0.1:{server.getsockname()[1]}"
    server.close()
    for timer in timers:
        timer.cancel()
    for conn in held:
        conn.close()


@pytest.mark.parametrize("configured, issuer", [
    ("/o/cal/", "/o/cal/"), ("/o/cal", "/o/cal/"), ("/o/cal/", "/o/cal"), ("/o/cal", "/o/cal")])
def test_sign_in_with_a_provider_over_http(radicale_server, configured, issuer):
    # The issuers may differ by a trailing slash, and the secret is sent as it is.
    sent = []

    class Provider(BaseHTTPRequestHandler):
        def answer(self, data):
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.answer({
                "/o/cal/.well-known/openid-configuration": {
                    "issuer": base + issuer, "authorization_endpoint": base + "/authorize",
                    "token_endpoint": base + "/token", "userinfo_endpoint": base + "/userinfo"},
                "/userinfo": {"sub": "1", "preferred_username": "alice"},
            }[self.path])

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            sent.append(self.headers["Authorization"])
            self.answer({"access_token": "at", "token_type": "Bearer"})

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    base = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        c = create_app({**BASE_CFG, "DB_PATH": radicale_server["db"],
                        "RADICALE_INTERNAL_URL": radicale_server["url"],
                        "SERVICE_SECRET": radicale_server["secret"],
                        "OIDC_ISSUER": base + configured,
                        "OIDC_CLIENT_SECRET": "a+b/c%2B="}).test_client()
        state = re.search(r"state=([^&]+)", c.get("/login").headers["Location"]).group(1)
        assert c.get(f"/callback?code=abc&state={state}").status_code == 302
        with c.session_transaction() as s:
            assert s["user"] == "alice"
    finally:
        server.shutdown()
        server.server_close()
    assert sent == ["Basic " + base64.b64encode(b"calendar:a+b/c%2B=").decode()]


def silent_idp_app(radicale_server, monkeypatch, base, loaded):
    monkeypatch.setattr(web, "IDP_TIMEOUT", 0.5)
    app = create_app({**BASE_CFG, "DB_PATH": radicale_server["db"],
                      "RADICALE_INTERNAL_URL": radicale_server["url"],
                      "SERVICE_SECRET": radicale_server["secret"],
                      "OIDC_ISSUER": base})
    if loaded:  # skip discovery, so the call under test is the one that hangs
        app.extensions["oidc_client"].server_metadata.update({
            "_loaded_at": time.time(), "authorization_endpoint": base + "/authorize",
            "token_endpoint": base + "/token", "userinfo_endpoint": base + "/userinfo",
            "jwks_uri": base + "/jwks"})
    return app


def test_login_times_out_when_identity_provider_does_not_answer(
        radicale_server, monkeypatch, silent_idp):
    app = silent_idp_app(radicale_server, monkeypatch, silent_idp, loaded=False)
    started = time.monotonic()
    r = app.test_client().get("/login")
    assert time.monotonic() - started < 4
    assert r.status_code == 504 and b"Sign-in timed out" in r.data


def test_callback_times_out_when_token_endpoint_does_not_answer(
        radicale_server, monkeypatch, silent_idp):
    app = silent_idp_app(radicale_server, monkeypatch, silent_idp, loaded=True)
    c = app.test_client()
    state = re.search(r"state=([^&]+)", c.get("/login").headers["Location"]).group(1)
    started = time.monotonic()
    r = c.get(f"/callback?code=abc&state={state}")
    assert time.monotonic() - started < 4
    assert r.status_code == 504 and b"Sign-in timed out" in r.data
    with c.session_transaction() as s:
        assert "user" not in s


def test_callback_times_out_when_userinfo_does_not_answer(
        radicale_server, monkeypatch, silent_idp):
    app = silent_idp_app(radicale_server, monkeypatch, silent_idp, loaded=True)
    monkeypatch.setattr(app.extensions["oidc_client"], "authorize_access_token",
                        lambda: {"access_token": "at", "token_type": "Bearer"})
    c = app.test_client()
    started = time.monotonic()
    r = c.get("/callback")
    assert time.monotonic() - started < 4
    assert r.status_code == 504 and b"Sign-in timed out" in r.data
    with c.session_transaction() as s:
        assert "user" not in s


def test_callback_times_out_when_signing_keys_do_not_answer(
        radicale_server, monkeypatch, silent_idp):
    # The token endpoint answers with an ID token; fetching the keys to verify it hangs.
    class Token(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.dumps({"access_token": "at", "token_type": "Bearer",
                               "id_token": "a.b.c"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    token_server = ThreadingHTTPServer(("127.0.0.1", 0), Token)
    threading.Thread(target=token_server.serve_forever, daemon=True).start()
    try:
        app = silent_idp_app(radicale_server, monkeypatch, silent_idp, loaded=True)
        metadata = app.extensions["oidc_client"].server_metadata
        metadata["token_endpoint"] = f"http://127.0.0.1:{token_server.server_port}/token"
        c = app.test_client()
        state = re.search(r"state=([^&]+)", c.get("/login").headers["Location"]).group(1)
        started = time.monotonic()
        r = c.get(f"/callback?code=abc&state={state}")
        assert time.monotonic() - started < 4
        assert r.status_code == 504 and b"Sign-in timed out" in r.data
        with c.session_transaction() as s:
            assert "user" not in s
    finally:
        token_server.shutdown()
        token_server.server_close()


def test_session_ends_twelve_hours_after_sign_in_however_active(app, monkeypatch):
    c = signed_in(app)
    with c.session_transaction() as s:
        start = s["since"]
    for hours in (0, 4, 8, 11.9):  # every request renews the cookie...
        monkeypatch.setattr(web, "time_now", lambda h=hours: start + int(h * 3600))
        assert c.get("/calendar").status_code == 200
    with c.session_transaction() as s:
        s["_flashes"] = [("message", "Deleted Work.")]  # from the last request before
    monkeypatch.setattr(web, "time_now", lambda: start + 12 * 3600)
    r = c.get("/calendar")  # ...but not the time since sign-in
    assert r.status_code == 302 and r.headers["Location"] == "/"
    with c.session_transaction() as s:
        assert dict(s) == {}
    body = c.get("/").data
    assert b"Sign in" in body and b"Deleted Work." not in body


def test_first_request_after_session_end_can_be_a_post(app, monkeypatch):
    # The ended session still holds a valid CSRF token; the POST must not run.
    c = signed_in(app)
    state = {"data": {"nonce": "n"}, "exp": time.time() + 3600}
    with c.session_transaction() as s:
        s["_state_oidc_abc"] = state  # Authlib's, for a sign-in already under way
    monkeypatch.setattr(web, "time_now", lambda: int(time.time()) + 12 * 3600)
    r = c.post("/settings/app-passwords", data={"csrf": "tok", "label": "Phone"})
    assert r.status_code == 400 and b"Your session expired" in r.data
    assert app.test_store.list("alice") == []
    with c.session_transaction() as s:
        assert dict(s) == {"_state_oidc_abc": state}


@pytest.mark.parametrize("since", ["missing", "a string", "a float", "in the future"])
def test_session_without_a_valid_sign_in_time_is_ended(app, since):
    c = signed_in(app)
    with c.session_transaction() as s:
        now = int(time.time())
        if since == "missing":
            del s["since"]
        else:
            # A recent float would pass the age check; only the type check ends it.
            s["since"] = {"a string": str(now), "a float": now - 10.0,
                          "in the future": now + 3600}.get(since, since)
    r = c.get("/calendar")
    assert r.status_code == 302 and r.headers["Location"] == "/"
    with c.session_transaction() as s:
        assert dict(s) == {}


def test_sign_out_ends_every_session_of_the_user(app):
    laptop, phone, bob = signed_in(app), signed_in(app), signed_in(app, "bob")
    copied = app.test_client()
    copied.set_cookie("cal_session", laptop.get_cookie("cal_session").value)
    assert copied.get("/calendar").status_code == 200
    assert laptop.post("/logout", data={"csrf": "tok"}).status_code == 302
    # The copy's first request after sign-out is a POST with a valid CSRF token.
    r = copied.post("/settings/app-passwords", data={"csrf": "tok", "label": "Phone"})
    assert r.status_code == 400
    assert app.test_store.list("alice") == []
    with copied.session_transaction() as s:
        assert dict(s) == {}
    for c in (laptop, phone):
        r = c.get("/calendar")
        assert r.status_code == 302 and r.headers["Location"] == "/"
    # Other users stay signed in.
    assert bob.get("/calendar").status_code == 200


def test_sign_out_ends_only_the_signed_in_users_sessions(app):
    alice, bob = signed_in(app), signed_in(app, "bob")
    alices = app.test_store.session_key("alice")
    bobs = app.test_store.session_key("bob")
    assert alices is not None and bobs is not None
    # No request field may choose whose sessions end.
    r = bob.post("/logout?user=alice", data={"csrf": "tok", "user": "alice"})
    assert r.status_code == 302
    assert app.test_store.session_key("alice") == alices
    assert alice.get("/calendar").status_code == 200
    assert app.test_store.session_key("bob") != bobs  # bob's sessions did end


def test_revoke_user_ends_web_sessions_and_device_sync(app):
    r = app.radicale
    _, pw = app.test_store.create("alice", "Phone")
    _, bobs = app.test_store.create("bob", "Phone")
    alice, bob = signed_in(app), signed_in(app, "bob")

    def propfind(user, password):
        return requests.request("PROPFIND", f"{r['url']}/{user}/", auth=(user, password),
                                headers={"Depth": "0"}, timeout=10).status_code

    assert propfind("alice", pw) == 207
    assert alice.get("/calendar").status_code == 200
    assert cli_main(["--db", r["db"], "revoke-user", "alice"]) == 0
    assert propfind("alice", pw) == 401
    resp = alice.get("/calendar")
    assert resp.status_code == 302 and resp.headers["Location"] == "/"
    # bob keeps both.
    assert propfind("bob", bobs) == 207
    assert bob.get("/calendar").status_code == 200


def test_delete_user_ends_web_sessions_and_device_sync(app):
    r = app.radicale
    _, pw = app.test_store.create("alice", "Phone")
    _, bobs = app.test_store.create("bob", "Phone")
    alice, bob = signed_in(app), signed_in(app, "bob")

    def propfind(user, password):
        return requests.request("PROPFIND", f"{r['url']}/{user}/", auth=(user, password),
                                headers={"Depth": "0"}, timeout=10).status_code

    assert propfind("alice", pw) == 207
    assert alice.get("/settings").status_code == 200
    bob_key = app.test_store.session_key("bob")
    assert cli_main(["--db", r["db"], "delete-user", "alice", "--yes"]) == 0
    assert propfind("alice", pw) == 401
    resp = alice.get("/calendar")
    assert resp.status_code == 302 and resp.headers["Location"] == "/"
    # Nothing that request or the refused device did brought a row back.
    assert not any(app.test_store.user_rows("alice").values())
    # bob keeps both.
    assert app.test_store.session_key("bob") == bob_key
    assert propfind("bob", bobs) == 207
    assert bob.get("/calendar").status_code == 200


def test_app_password_over_the_limit_is_refused(app, monkeypatch):
    monkeypatch.setattr(store_mod, "MAX_APP_PASSWORDS", 2)
    c = signed_in(app)
    for n in range(2):
        assert c.post("/settings/app-passwords",
                      data={"csrf": "tok", "label": f"Device {n}"}).status_code == 200
    r = c.post("/settings/app-passwords", data={"csrf": "tok", "label": "Third"})
    assert r.status_code == 400 and b"revoke one you no longer use first" in r.data
    assert sorted(e.label for e in app.test_store.list("alice")) == ["Device 0", "Device 1"]


@pytest.mark.parametrize("meanwhile", ["revoke-user", "key row deleted"])
def test_app_password_created_while_user_is_revoked_is_revoked(app, monkeypatch, caplog,
                                                               meanwhile):
    # The user is signed out everywhere between the request's session check and
    # its insert, so only the route's re-check can revoke the new password.
    c = signed_in(app)
    create = Store.create

    def end_sessions_then_create(self, username, label, expires_days, read_only=False):
        if meanwhile == "revoke-user":
            assert cli_main(["--db", app.radicale["db"], "revoke-user", username]) == 0
        else:  # an operator cleaning up by hand
            db = sqlite3.connect(app.radicale["db"])
            with db:
                db.execute("DELETE FROM web_sessions WHERE username = ?", (username,))
            db.close()
        return create(self, username, label, expires_days, read_only)

    monkeypatch.setattr(Store, "create", end_sessions_then_create)
    r = c.post("/settings/app-passwords", data={"csrf": "tok", "label": "Phone"})
    assert r.status_code == 400 and b"Your session expired" in r.data
    assert app.test_store.list("alice") == []
    assert _audit(caplog) == []  # revoked again, so no creation to record


def _store_clock(monkeypatch, when):
    """Freeze the clock of the store only, so that sessions don't age."""
    now = int(datetime.fromisoformat(when).timestamp())
    monkeypatch.setattr(store_mod, "time", SimpleNamespace(
        time=lambda: now, monotonic=time.monotonic, sleep=time.sleep))
    return now


@pytest.mark.parametrize("choice, days, shown", [
    ("", None, "Never"),
    ("30", 30, "Tue, Mar 31, 2026 11:30am"),
    ("90", 90, "Sat, May 30, 2026 11:30am"),
    ("365", 365, "Mon, Mar 1, 2027 10:30am"),
])
def test_app_password_expiry_choice_is_stored_and_shown(app, monkeypatch, caplog,
                                                        choice, days, shown):
    now = _store_clock(monkeypatch, "2026-03-01T15:30:00+00:00")
    c = signed_in(app)
    r = c.post("/settings/app-passwords",
               data={"csrf": "tok", "label": "Guest", "expires": choice})
    assert r.status_code == 200
    [entry] = app.test_store.list("alice")
    assert entry.expires_at == (None if days is None else now + days * 86400)
    assert f"<dt>Expires</dt><dd>{shown}</dd>" in r.get_data(as_text=True)
    assert _audit(caplog) == [
        f'audit action=app-password-create user="alice" id="{entry.id}" label="Guest"'
        f' expires_days="{days or "never"}"']
    password = re.search(rb'class="secret">([a-z0-9-]+)<', r.data).group(1).decode()
    assert _propfind_status(app, password) == 207


@pytest.mark.parametrize("choice", ["0", "1", "31", "-30", "030", "30 ", "3650", "never", "None"])
def test_app_password_with_another_expiry_is_refused(app, caplog, choice):
    c = signed_in(app)
    r = c.post("/settings/app-passwords",
               data={"csrf": "tok", "label": "Phone", "expires": choice})
    assert r.status_code == 400 and b"Unknown expiry choice." in r.data
    assert app.test_store.list("alice", include_revoked=True) == []
    assert _audit(caplog) == []


def test_settings_offers_expiry_choices_and_shows_each_expiry(app):
    c = signed_in(app)
    entries = {label: app.test_store.create("alice", label, days)[0]
               for label, days in (("Forever", None), ("Later", 30), ("Gone", 30))}
    db = sqlite3.connect(app.radicale["db"])
    with db:
        for label, when in (("Later", "2099-06-15T16:00:00+00:00"),
                            ("Gone", "2026-01-02T16:00:00+00:00")):
            db.execute("UPDATE app_passwords SET expires_at = ? WHERE id = ?",
                       (int(datetime.fromisoformat(when).timestamp()), entries[label].id))
    db.close()
    page = c.get("/settings").get_data(as_text=True)
    select = page.split('<select name="expires">', 1)[1].split("</select>", 1)[0]
    assert re.findall(r'<option value="([^"]*)">([^<]*)</option>', select) == [
        ("", "Never"), ("30", "After 30 days"), ("90", "After 90 days"),
        ("365", "After 365 days")]
    assert "<th>Last synced</th><th>Expires</th>" in page
    for label, shown in (("Forever", "Never"), ("Later", "Mon, Jun 15, 2099 12pm"),
                         ("Gone", "Expired")):
        row = page.split(f"<td>{label}</td>", 1)[1].split("</tr>", 1)[0]
        # Created, last synced, expires.
        assert re.findall(r'<td class="muted">([^<]*)</td>', row)[2] == shown, label
        url = f"/settings/app-passwords/{entries[label].id}/revoke"
        confirm = c.get(url).get_data(as_text=True)
        assert f"<dt>Expires</dt><dd>{shown}</dd>" in confirm, label
        assert ("This password has expired" in confirm) == (label == "Gone")
        assert ("will stop syncing" in confirm) == (label != "Gone")
    # An expired one can still be revoked.
    assert c.post(f"/settings/app-passwords/{entries['Gone'].id}/revoke",
                  data={"csrf": "tok"}).status_code == 302
    assert sorted(e.label for e in app.test_store.list("alice")) == ["Forever", "Later"]


def test_signing_in_again_keeps_other_sessions(app, monkeypatch):
    monkeypatch.setattr(app.extensions["oidc_client"], "authorize_access_token",
                        lambda: {"userinfo": {"preferred_username": "alice"}})
    laptop, phone = app.test_client(), app.test_client()
    laptop.get("/callback")
    phone.get("/callback")
    assert laptop.get("/calendar").status_code == 200
    assert phone.get("/calendar").status_code == 200


def test_sign_in_after_sign_out_works(app, monkeypatch):
    monkeypatch.setattr(app.extensions["oidc_client"], "authorize_access_token",
                        lambda: {"userinfo": {"preferred_username": "alice"}})
    old = signed_in(app)
    stale = app.test_client()
    stale.set_cookie("cal_session", old.get_cookie("cal_session").value)
    assert old.post("/logout", data={"csrf": "tok"}).status_code == 302
    c = app.test_client()
    c.get("/callback")
    assert c.get("/calendar").status_code == 200
    assert old.get("/calendar").status_code == 302
    # A copy of the old session can't sign out the new one.
    key = app.test_store.session_key("alice")
    assert stale.post("/logout", data={"csrf": "tok"}).status_code == 400
    assert app.test_store.session_key("alice") == key
    assert c.get("/calendar").status_code == 200


@pytest.mark.parametrize("key", ["missing", "wrong", "not a string", "no key stored"])
def test_session_without_the_users_session_key_is_ended(app, key):
    c = signed_in(app)
    with c.session_transaction() as s:
        if key == "missing":
            del s["key"]
        elif key == "no key stored":
            s["user"] = "carol"  # signed in once, but carol has no key in the store
        else:
            s["key"] = {"wrong": "x" * 43, "not a string": 5}[key]
    r = c.get("/calendar")
    assert r.status_code == 302 and r.headers["Location"] == "/"
    with c.session_transaction() as s:
        assert dict(s) == {}


@pytest.mark.parametrize("id_token, info, user", [
    # The ID token lacks the username claim, so the UserInfo endpoint is asked.
    ({"sub": "s-1"}, {"sub": "s-1", "preferred_username": "alice"}, "alice"),
    ({"sub": "s-1"}, {"sub": "s-2", "preferred_username": "bob"}, None),  # someone else
    ({"sub": "s-1"}, {"preferred_username": "bob"}, None),  # no subject
    ({"sub": "s-1"}, {"sub": "S-1", "preferred_username": "bob"}, None),  # exact match only
    ({}, {"preferred_username": "bob"}, None),  # no subject; Authlib refuses this today
    ({}, {"sub": "s-1", "preferred_username": "bob"}, None),  # nor can UserInfo supply one
    (None, {"preferred_username": "alice"}, "alice"),  # no ID token to check against
])
def test_callback_checks_userinfo_subject(app, monkeypatch, caplog, id_token, info, user):
    token = {"access_token": "at"} if id_token is None else {"access_token": "at",
                                                             "userinfo": id_token}
    client = app.extensions["oidc_client"]
    monkeypatch.setattr(client, "authorize_access_token", lambda: dict(token))
    monkeypatch.setattr(client, "userinfo", lambda token: dict(info))
    c = app.test_client()
    r = c.get("/callback")
    with c.session_transaction() as s:
        assert s.get("user") == user
    if user:
        assert r.status_code == 302 and r.headers["Location"].endswith("/calendar")
    else:
        assert r.status_code == 403 and b"couldn&#39;t be verified" in r.data
        assert "UserInfo subject doesn't match the ID token's" in caplog.text
        assert app.test_store.session_key("bob") is None


@pytest.mark.parametrize("sub, user", [("s-1", "alice"), ("s-2", None)])
def test_callback_checks_userinfo_subject_when_asking_for_groups(app, monkeypatch, caplog,
                                                                 sub, user):
    # The ID token names the user but not their groups, so UserInfo is asked.
    monkeypatch.setitem(app.config, "ALLOWED_GROUPS", {"cal"})
    client = app.extensions["oidc_client"]
    monkeypatch.setattr(client, "authorize_access_token", lambda: {
        "access_token": "at", "userinfo": {"sub": "s-1", "preferred_username": "alice"}})
    monkeypatch.setattr(client, "userinfo", lambda token: {
        "sub": sub, "preferred_username": user or "bob", "groups": ["cal"]})
    c = app.test_client()
    r = c.get("/callback")
    with c.session_transaction() as s:
        assert s.get("user") == user
    if user:
        assert r.status_code == 302 and r.headers["Location"].endswith("/calendar")
    else:
        assert r.status_code == 403 and b"couldn&#39;t be verified" in r.data
        assert "UserInfo subject doesn't match the ID token's" in caplog.text
        assert app.test_store.session_key("bob") is None


def test_userinfo_about_another_user_is_refused_with_authlibs_own_client(app, monkeypatch, caplog):
    # Only the token is made up: Authlib itself fetches UserInfo, and may check it too.
    asked = []

    class UserInfo(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.headers["Authorization"])
            body = json.dumps({"sub": "s-2", "preferred_username": "bob"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), UserInfo)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = app.extensions["oidc_client"]
        client.server_metadata.update({
            "_loaded_at": time.time(),
            "userinfo_endpoint": f"http://127.0.0.1:{server.server_port}/userinfo"})
        monkeypatch.setattr(client, "authorize_access_token", lambda: {
            "access_token": "at", "token_type": "Bearer", "userinfo": {"sub": "s-1"}})
        c = app.test_client()
        r = c.get("/callback")
    finally:
        server.shutdown()
        server.server_close()
    assert asked == ["Bearer at"]
    assert r.status_code == 403 and b"couldn&#39;t be verified" in r.data
    assert "UserInfo subject doesn't match the ID token's" in caplog.text
    with c.session_transaction() as s:
        assert "user" not in s
    assert app.test_store.session_key("bob") is None


def test_callback_denies_unmapped_user(app, monkeypatch):
    monkeypatch.setattr(app.extensions["oidc_client"], "authorize_access_token",
                        lambda: {"userinfo": {"preferred_username": "../evil"}})
    assert app.test_client().get("/callback").status_code == 403


def test_anonymous_post_is_refused_before_its_body_is_read(app, monkeypatch):
    read = []
    monkeypatch.setattr(Request, "form", property(lambda self: read.append(1) or {}))
    monkeypatch.setattr(Request, "get_data", lambda self, *a, **k: read.append(1) or b"")
    r = app.test_client().post("/settings/app-passwords", data={"label": "x" * 200_000})
    assert r.status_code == 400 and b"Your session expired" in r.data
    assert read == []  # neither parsed nor refused as too large
    assert app.test_store.list("alice") == []


def test_anonymous_import_is_refused_before_its_body_is_read(app, monkeypatch):
    read = []
    for name in ("form", "files"):
        monkeypatch.setattr(Request, name, property(lambda self: read.append(1) or {}))
    monkeypatch.setattr(Request, "get_data", lambda self, *a, **k: read.append(1) or b"")
    big = b"x" * (2 * web.MAX_IMPORT_BODY)
    r = app.test_client().post("/settings/import",
                               data={"name": "x", "file": (io.BytesIO(big), "a.ics")})
    assert r.status_code == 400 and b"Your session expired" in r.data
    assert read == []  # neither parsed nor refused as too large


def test_import_limit_is_only_for_a_signed_in_user(app):
    # A session with a token but no user, which the app itself never makes.
    c = app.test_client()
    with c.session_transaction() as s:
        s["csrf"] = "tok"
    r = import_file(c, b"x" * web.MAX_REQUEST_BODY)
    assert r.status_code == 413


def test_oversized_post_is_refused(app):
    c = signed_in(app)
    r = c.post("/settings/app-passwords",
               data={"csrf": "tok", "label": "Phone", "pad": "x" * web.MAX_REQUEST_BODY})
    assert r.status_code == 413 and b"too large to send, so nothing was saved" in r.data
    assert app.test_store.list("alice") == []
    # A normal form still fits.
    r = c.post("/settings/app-passwords", data={"csrf": "tok", "label": "Phone"})
    assert r.status_code == 200
    assert [e.label for e in app.test_store.list("alice")] == ["Phone"]


@pytest.mark.parametrize("path", ["/settings/app-passwords", "/settings/import"])
def test_chunked_post_is_refused(app, path):
    # As gunicorn passes a chunked body on: no Content-Length, input terminated.
    # Werkzeug would read it up to the limit and parse what it got.
    c = signed_in(app)
    body = b"csrf=tok&label=Phone&pad=" + b"x" * (2 * web.MAX_REQUEST_BODY)
    builder = EnvironBuilder(path=path, method="POST",
                             input_stream=io.BytesIO(body),
                             content_type="application/x-www-form-urlencoded",
                             headers={"Transfer-Encoding": "chunked",
                                      "Cookie": "cal_session=" + c.get_cookie("cal_session").value})
    environ = builder.get_environ()
    del environ["CONTENT_LENGTH"]
    environ["wsgi.input_terminated"] = True
    # Straight to the app: the test client would rebuild this environ.
    app_iter, status, _ = run_wsgi_app(app, environ)
    page = b"".join(app_iter)
    assert status.startswith("411") and b"in a way this site doesn&#39;t accept" in page
    assert app.test_store.list("alice") == []


def test_radicale_image_installs_only_hashed_downloads():
    dockerfile = Path(__file__).parent.parent / "docker" / "radicale.Dockerfile"
    text = dockerfile.read_text(encoding="utf-8").replace("\\\n", " ")
    pkgsrc = re.search(r"^FROM\s+scratch\s+AS\s+pkgsrc$(.*?)^FROM\s", text, re.M | re.S)[1]
    copies = [line.split() for line in pkgsrc.splitlines() if line.startswith("COPY ")]
    assert any("docker/requirements-build.txt" in copy and copy[-1] == "/" for copy in copies)
    run, = [run for run in re.findall(r"^\s*RUN\s+(.*)$", text, re.M | re.I) if "pip" in run]
    # The whole RUN, so another requirement, option or command fails here: the hashed
    # build backend goes into the tmpfs, then it builds the package, with nothing left
    # for pip to download, and then pip is removed.
    assert [shlex.split(part) for part in run.split("&&")] == [
        ["--mount=type=bind,from=pkgsrc,target=/src,rw",
         "--mount=type=tmpfs,target=/buildtools",
         "/app/bin/python", "-m", "pip", "install", "--no-cache-dir", "--require-hashes",
         "--target", "/buildtools", "-r", "/src/requirements-build.txt"],
        ["PYTHONPATH=/buildtools", "/app/bin/python", "-m", "pip", "install",
         "--no-cache-dir", "--no-deps", "--no-build-isolation", "/src"],
        ["/app/bin/python", "-m", "pip", "uninstall", "-y", "pip"],
        ["/usr/local/bin/python", "-m", "pip", "uninstall", "-y", "pip"],
        ["rm", "-r", "/usr/local/lib/python3.*/ensurepip/_bundled"],
    ]


def _web_image_gunicorn_cmd():
    dockerfile = Path(__file__).parent.parent / "docker" / "web.Dockerfile"
    text = dockerfile.read_text(encoding="utf-8").replace("\\\n", " ")
    cmds = re.findall(r"^\s*CMD\s+(.*)$", text, re.M | re.I)
    assert len(cmds) == 1  # HEALTHCHECK's CMD is part of its own line
    assert not re.search(r"^\s*ENTRYPOINT\b", text, re.M | re.I)
    cmd = json.loads(cmds[0])  # exec form; Docker would run anything else in a shell
    assert cmd[0] == "gunicorn" and "--access-logfile" in cmd
    # gunicorn keeps the last of a repeated option; there must be only one of each.
    assert cmd.count("--access-logformat") == 1 and cmd.count("--logger-class") == 1
    return cmd


# gunicorn's default with the request line (%(r)s, which has the query) split into
# method, path and protocol.
ACCESS_LOG_FORMAT = '%(h)s %(l)s %(u)s %(t)s "%(m)s %(U)s %(H)s" %(s)s %(b)s "%(f)s" "%(a)s"'


def test_web_image_access_log_leaves_out_query_strings():
    # The sign-in callback's query string holds the OIDC authorization code.
    cmd = _web_image_gunicorn_cmd()
    # Exactly this, so no atom with the URL or a header that could carry it gets in.
    assert cmd[cmd.index("--access-logformat") + 1] == ACCESS_LOG_FORMAT
    # %(U)s comes from the logger below, not from gunicorn's decoded PATH_INFO.
    assert cmd[cmd.index("--logger-class") + 1] == (
        "radicale_oauth_webview.web.accesslog.AccessLogger")


gunicorn_only = pytest.mark.skipif(sys.platform == "win32",
                                   reason="gunicorn needs fcntl, which Windows lacks")


@pytest.mark.parametrize("text, logged", [
    ("/x%0a192.0.2.9%20-%20-", "/x%0a192.0.2.9%20-%20-"),  # percent-encoding stays
    ("/x\n\r\t\x00\x1b[31m\x7f\x85\x9b", "/x\\x0a\\x0d\\x09\\x00\\x1b[31m\\x7f\\x85\\x9b"),
    ('a\\x0a"b', "a\\x5cx0a\\x22b"),  # a backslash or quote can't fake an escape or end a field
    ("\xe9\u2028\U0001f600", "\\xe9\\u2028\\U0001f600"),
    ("Mozilla/5.0 (X11; Linux) ~", "Mozilla/5.0 (X11; Linux) ~"),
])
def test_log_safe_escapes_what_a_terminal_or_log_reader_would_act_on(text, logged):
    from radicale_oauth_webview.web.logsafe import log_safe

    assert log_safe(text) == logged


@pytest.fixture
def web_image_logger(tmp_path):
    """The web image's gunicorn logger, configured from its CMD, writing to files."""
    from gunicorn.config import Config

    cfg = Config()
    args = cfg.parser().parse_args(_web_image_gunicorn_cmd()[1:])
    for key, value in vars(args).items():  # as gunicorn's own load_config does
        if value is not None and key != "args":
            cfg.set(key.lower(), value)
    cfg.set("accesslog", str(tmp_path / "access.log"))
    cfg.set("errorlog", str(tmp_path / "error.log"))
    logs = [logging.getLogger(name) for name in ("gunicorn.access", "gunicorn.error")]
    saved = [(log.propagate, log.level) for log in logs]
    logger = cfg.logger_class(cfg)
    yield logger
    for log, (propagate, level) in zip(logs, saved, strict=True):
        for handler in log.handlers[:]:
            handler.close()
            log.removeHandler(handler)
        log.propagate, log.level = propagate, level


@gunicorn_only
def test_web_image_access_log_line_has_no_code_and_no_forged_line(web_image_logger,
                                                                  tmp_path):
    forged = '192.0.2.9 - - [x] "GET /admin HTTP/1.1" 200'
    raw = "/x%0a" + forged.replace(" ", "%20").replace('"', "%22")
    environ = {"REQUEST_METHOD": "GET", "RAW_URI": raw + "?code=s3cr3t&state=x",
               "PATH_INFO": "/x\n" + forged, "QUERY_STRING": "code=s3cr3t&state=x",
               "SERVER_PROTOCOL": "HTTP/1.1", "REMOTE_ADDR": "192.0.2.1",
               "HTTP_REFERER": "https://example.com/\x85\x9b31m",
               # gunicorn 27 refuses C0 controls in headers; this checks the escaping anyway.
               "HTTP_USER_AGENT": 'x\x1b[2J\x7f"\n' + forged}
    web_image_logger.access(SimpleNamespace(status="404 NOT FOUND", sent=0, headers=[]),
                            SimpleNamespace(headers=[]), environ, timedelta(seconds=0))
    logged = (tmp_path / "access.log").read_text(encoding="utf-8")
    assert "s3cr3t" not in logged
    line, = logged.splitlines()  # splitlines() also breaks at U+0085
    assert logged == line + "\n" and all(" " <= ch <= "~" for ch in line)
    assert line.startswith('192.0.2.1 - - [')
    assert line.endswith(
        f'] "GET {raw} HTTP/1.1" 404 0 "https://example.com/\\x85\\x9b31m"'
        ' "x\\x1b[2J\\x7f\\x22\\x0a192.0.2.9 - - [x] \\x22GET /admin HTTP/1.1\\x22 200"')


@gunicorn_only
@pytest.mark.parametrize("credentials", [b"s3cr3tt0ken", b"alice:s3cr3t"])
def test_web_image_access_log_has_no_basic_auth_user(web_image_logger, tmp_path,
                                                     credentials):
    # gunicorn logs everything before the first colon of a Basic header as the user.
    encoded = base64.b64encode(credentials).decode()
    environ = {"REQUEST_METHOD": "GET", "RAW_URI": "/", "PATH_INFO": "/",
               "SERVER_PROTOCOL": "HTTP/1.1", "REMOTE_ADDR": "192.0.2.1",
               "HTTP_AUTHORIZATION": "Basic " + encoded}
    web_image_logger.access(SimpleNamespace(status="200 OK", sent=0, headers=[]),
                            SimpleNamespace(headers=[]), environ, timedelta(seconds=0))
    line = (tmp_path / "access.log").read_text(encoding="utf-8")
    assert line.startswith("192.0.2.1 - - [")
    for secret in (credentials.decode(), encoded, "s3cr3t", "alice"):
        assert secret not in line


@gunicorn_only
def test_web_image_access_log_record_args_hold_only_the_logged_atoms(web_image_logger):
    # When a handler fails, logging prints the record's args to stderr.
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    web_image_logger.access_log.addHandler(Capture())
    environ = {"REQUEST_METHOD": "GET", "RAW_URI": "/callback?code=s3cr3t&state=x",
               "PATH_INFO": "/callback", "QUERY_STRING": "code=s3cr3t&state=x",
               "SERVER_PROTOCOL": "HTTP/1.1", "REMOTE_ADDR": "192.0.2.1",
               "HTTP_USER_AGENT": "curl/8.0", "HTTP_COOKIE": "session=s3ssi0n"}
    req = SimpleNamespace(headers=[("Cookie", "session=s3ssi0n"),
                                   ("Authorization", "Bearer t0k3n")])
    resp = SimpleNamespace(status="200 OK", sent=5, headers=[("Set-Cookie", "x=s3t")])
    web_image_logger.access(resp, req, environ, timedelta(seconds=0))
    record, = records
    assert set(record.args) == {"h", "l", "u", "t", "m", "U", "H", "s", "b", "f", "a"}
    shown = repr(dict(record.args))
    for secret in ("s3cr3t", "s3ssi0n", "t0k3n", "s3t"):
        assert secret not in shown
    assert record.getMessage().endswith(
        '"GET /callback HTTP/1.1" 200 5 "-" "curl/8.0"')


@gunicorn_only
def test_access_log_record_args_follow_header_atoms_of_any_case(web_image_logger,
                                                                tmp_path):
    # %%({cookie}i)s is a literal, not an atom; header atoms match case-insensitively.
    web_image_logger.cfg.set(
        "access_log_format",
        "%({X-Forwarded-For}i)s %({X-Request-Id}o)s %(U)s %%({cookie}i)s")
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    web_image_logger.access_log.addHandler(Capture())
    environ = {"REQUEST_METHOD": "GET", "RAW_URI": "/x", "PATH_INFO": "/x",
               "SERVER_PROTOCOL": "HTTP/1.1", "REMOTE_ADDR": "192.0.2.1"}
    req = SimpleNamespace(headers=[("X-FORWARDED-for", "192.0.2.7"),
                                   ("Cookie", "session=s3ssi0n")])
    resp = SimpleNamespace(status="200 OK", sent=0, headers=[("x-request-ID", "r-1")])
    web_image_logger.access(resp, req, environ, timedelta(seconds=0))
    record, = records
    assert set(record.args) == {"{x-forwarded-for}i", "{x-request-id}o", "U"}
    assert "s3ssi0n" not in repr(dict(record.args))
    assert record.getMessage() == "192.0.2.7 r-1 /x %({cookie}i)s"


@gunicorn_only
@pytest.mark.parametrize("raw_uri, logged", [
    ("http://alice:s3cr3t@example.com/cb?code=x", "http://example.com/cb"),
    ("https://s3cr3t@example.com:8443/cb", "https://example.com:8443/cb"),
    ("/cb/a@b", "/cb/a@b"),  # an @ in a path is kept
    ("http://example.com/a@b", "http://example.com/a@b"),
])
def test_web_image_access_log_leaves_out_userinfo(web_image_logger, tmp_path,
                                                  raw_uri, logged):
    environ = {"REQUEST_METHOD": "GET", "RAW_URI": raw_uri, "PATH_INFO": "/cb",
               "SERVER_PROTOCOL": "HTTP/1.1", "REMOTE_ADDR": "192.0.2.1"}
    web_image_logger.access(SimpleNamespace(status="200 OK", sent=0, headers=[]),
                            SimpleNamespace(headers=[]), environ, timedelta(seconds=0))
    line = (tmp_path / "access.log").read_text(encoding="utf-8")
    assert "s3cr3t" not in line and f'"GET {logged} HTTP/1.1" 200' in line


@gunicorn_only
def test_web_image_error_log_leaves_out_query_strings(web_image_logger, tmp_path):
    # What gunicorn's workers log when handling a request raises (workers/base.py).
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        web_image_logger.exception("Error handling request %s %s", "GET",
                                   "/callback?code=s3cr3t&state=x")
        web_image_logger.exception("Error handling request %s", "/x\n%0a?code=s3cr3t")
    logged = (tmp_path / "error.log").read_text(encoding="utf-8")
    assert "s3cr3t" not in logged and "RuntimeError: boom" in logged
    assert "Error handling request GET /callback?(rest not logged)\n" in logged
    assert "Error handling request /x\\x0a%0a?(rest not logged)\n" in logged


@gunicorn_only
def test_web_image_error_log_leaves_out_query_of_unparsable_request(web_image_logger,
                                                                   tmp_path):
    # gunicorn's own message for a request line it rejects (workers/base.py).
    web_image_logger.warning("Invalid request from ip=192.0.2.1: Invalid HTTP request "
                             "line: 'GET /callback?code=s3cr3t\\tx HTTP/1.1'")
    web_image_logger.warning("Invalid request from ip=192.0.2.1: Invalid HTTP request "
                             "line: 'GET /x\xc3\xa9 HTTP/1.1'")
    web_image_logger.warning("Worker timeout?")  # other warnings are left alone
    logged = (tmp_path / "error.log").read_text(encoding="utf-8")
    assert "s3cr3t" not in logged
    assert "request line: 'GET /callback?(rest not logged)\n" in logged
    assert "'GET /x\\xc3\\xa9 HTTP/1.1'\n" in logged and "Worker timeout?\n" in logged


@gunicorn_only
@pytest.mark.parametrize("method", ["debug", "info", "warning", "error", "critical",
                                    "exception", "log"])
def test_web_image_error_log_redacts_request_messages_however_logged(web_image_logger,
                                                                    tmp_path, method):
    # The same messages, formatted with arguments or sent through another method,
    # as a later gunicorn might.
    web_image_logger.error_log.setLevel(logging.DEBUG)
    log = getattr(web_image_logger, method)
    if method == "log":
        log = partial(log, "warning")
    log("Invalid request from ip=%s: %s", "192.0.2.1",
        "Invalid HTTP request line: 'GET /a?code=s3cr3t HTTP/1.1'")
    log("Error handling request %s %s", "GET", "/b%0a?code=s3cr3t")
    log("Error handling request %s %s", "GET", "http://alice:s3cr3t@example.com/c")
    log("Ignored premature client disconnection. %s",
        "No more data after: b'Cookie: session=s3cr3t\\r\\n'")
    log("Worker %s?", "booted")  # other messages are formatted as usual
    log("Error handling request %s %s", "GET")  # a bad format doesn't raise
    log(ValueError("not a string?"))  # gunicorn's --reload logs an exception object
    logged = (tmp_path / "error.log").read_text(encoding="utf-8")
    assert "s3cr3t" not in logged
    # "[time] [pid] [LEVEL] message"; exception() outside an except adds "NoneType: None".
    lines = [line.split("] ", 3)[3] for line in logged.splitlines() if line.startswith("[")]
    assert lines == ["Invalid request from ip=192.0.2.1: Invalid HTTP request line: "
                     "'GET /a?(rest not logged)",
                     "Error handling request GET /b%0a?(rest not logged)",
                     "Error handling request GET http://example.com/c",
                     "Ignored premature client disconnection",
                     "Worker booted?",
                     "Error handling request",
                     "not a string?"]


def test_compose_reaches_radicale_by_its_fixed_address():
    # A name on the shared proxy network could be answered by another container,
    # which would then receive the web app's per-user Radicale credentials.
    compose = yaml.safe_load((Path(__file__).parent.parent / "compose.yaml").read_text(encoding="utf-8"))
    web_service, radicale = compose["services"]["web"], compose["services"]["radicale"]
    env = web_service["environment"]
    if isinstance(env, list):
        env = dict(item.partition("=")[::2] for item in env)
    url = urlsplit(env["RADICALE_INTERNAL_URL"])
    host = ipaddress.ip_address(url.hostname)  # an address, not a name
    assert (url.scheme, url.port, url.username) == ("http", 5232, None)
    backend = compose["networks"]["backend"]
    # Compose creates this network for the project, internal, with this subnet, as a
    # new bridge (driver_opts could attach it to an existing one) with IPv4 only.
    assert backend["internal"] is True
    assert set(backend) <= {"internal", "driver", "ipam", "labels"}
    assert backend.get("driver", "bridge") == "bridge"
    ipam = backend["ipam"]
    assert ipam.get("driver", "default") == "default"  # it honours ip_range
    assert set(ipam) <= {"driver", "config"}
    [pool] = ipam["config"]
    subnet = ipaddress.ip_network(pool["subnet"])
    dynamic = ipaddress.ip_network(pool["ip_range"])
    # No gateway or aux_addresses: stricter than needed (one on Radicale's address
    # only stops it starting), but it keeps the gateway check below simple.
    assert set(pool) == {"subnet", "ip_range"}
    fixed = ipaddress.ip_address(radicale["networks"]["backend"]["ipv4_address"])
    assert host == fixed and fixed in subnet and fixed not in dynamic
    # Depending on the Docker version, the gateway takes the subnet's first host or
    # the ip_range's first address (the ip_range check above excludes that one).
    assert fixed not in (subnet.network_address, subnet.network_address + 1,
                         subnet.broadcast_address)
    assert dynamic.subnet_of(subnet)
    assert "backend" in web_service["networks"]
    # No other service in the file is given Radicale's address: none is pulled in
    # from another file, shares another network namespace, or claims the address on
    # any network. (What a container can do on the bridge with NET_ADMIN or NET_RAW
    # is up to its capabilities, and compose.override.yaml or COMPOSE_FILE can add
    # services; neither is checked here.)
    assert "include" not in compose
    for name, other in compose["services"].items():
        if name == "radicale":
            continue
        assert "extends" not in other, name
        assert other.get("network_mode", "bridge") in ("bridge", "default", "none"), name
        networks = other.get("networks") or {}
        for entry in (networks.values() if isinstance(networks, dict) else ()):
            entry = entry or {}
            for claimed in [entry.get("ipv4_address"), *entry.get("link_local_ips", [])]:
                if claimed is not None:
                    claimed = ipaddress.ip_address(claimed)
                    assert fixed not in (claimed, getattr(claimed, "ipv4_mapped", None)), name


def test_release_workflow_pushes_the_images_compose_pulls():
    # The release must push to the namespace compose.yaml and .env.example pull from,
    # not to one derived from a secret that could name another account.
    root = Path(__file__).parent.parent
    workflow = yaml.safe_load((root / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    compose = yaml.safe_load((root / "compose.yaml").read_text(encoding="utf-8"))
    env_example = (root / ".env.example").read_text(encoding="utf-8")
    prefix = workflow["env"]["IMAGE_PREFIX"]
    assert "${{" not in prefix
    for name in ("radicale", "web"):
        expr = f"${{IMAGE_PREFIX:-{prefix}}}-{name}:${{IMAGE_TAG:-latest}}"
        image = compose["services"][name]["image"]
        # Either the whole value or nested as ${VAR:-<expr>}.
        assert re.search(rf"(^|:-){re.escape(expr)}(\}}|$)", image), image
    assert re.findall(r"^IMAGE_PREFIX=(.*)$", env_example, re.M) == [prefix]
    docker = workflow["jobs"]["docker"]
    assert docker["strategy"]["matrix"]["image"] == ["radicale", "web"]
    # A failure of one image must not cancel the other's push halfway.
    assert docker["strategy"]["fail-fast"] is False
    [push] = [step for step in docker["steps"]
              if str(step.get("uses", "")).startswith("docker/build-push-action@")]
    # A job or step env would shadow the top-level IMAGE_PREFIX.
    for env in (docker.get("env"), push.get("env"), workflow["jobs"]["release"].get("env")):
        assert "IMAGE_PREFIX" not in (env or {})
    assert push["with"]["tags"].splitlines() == [
        "${{ env.IMAGE_PREFIX }}-${{ matrix.image }}:${{ needs.release.outputs.version }}",
        "${{ env.IMAGE_PREFIX }}-${{ matrix.image }}:latest",
    ]


def test_release_workflow_builds_without_the_shared_cache():
    # CI writes the Actions cache and its code is not trusted like the release job,
    # which holds the Docker Hub token; the release must not read or write it.
    root = Path(__file__).parent.parent
    workflow = yaml.safe_load((root / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    [push] = [step for step in workflow["jobs"]["docker"]["steps"]
              if str(step.get("uses", "")).startswith("docker/build-push-action@")]
    assert "cache-from" not in push["with"]
    assert "cache-to" not in push["with"]
    assert push["with"]["no-cache"] is True
    [buildx] = [step for step in workflow["jobs"]["docker"]["steps"]
                if str(step.get("uses", "")).startswith("docker/setup-buildx-action@")]
    assert buildx["with"]["cache-binary"] is False


def test_release_workflow_keeps_docker_hub_secrets_in_the_push_job():
    # Only the docker job of release.yml mentions DOCKERHUB_ and it runs in the
    # dockerhub environment; no workflow-level env, other job or ci.yml mentions it.
    # The docker job needs the release job, which only runs for push events.
    root = Path(__file__).parent.parent
    workflow = yaml.safe_load((root / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    docker = workflow["jobs"]["docker"]
    assert docker["environment"] == "dockerhub"
    assert "secrets.DOCKERHUB_TOKEN" in yaml.safe_dump(docker)
    assert "DOCKERHUB_" not in yaml.safe_dump(workflow.get("env", {}))
    for name, job in workflow["jobs"].items():
        if name != "docker":
            assert "environment" not in job, name
            assert "DOCKERHUB_" not in yaml.safe_dump(job), name
    assert "DOCKERHUB_" not in (root / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "github.event.workflow_run.event == 'push'" in workflow["jobs"]["release"]["if"]
    assert "release" in docker["needs"]
    assert "needs.release.outputs.created" in docker["if"]


def test_release_workflow_attests_the_digests_it_pushes():
    # The attest job signs the digests the docker job pushed, also when only one image
    # was, and not when there was no release. Only it may sign, and it gets no other
    # permission. README.md's command accepts only this workflow on main.
    root = Path(__file__).parent.parent
    workflow = yaml.safe_load((root / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    docker, attest = workflow["jobs"]["docker"], workflow["jobs"]["attest"]
    images = docker["strategy"]["matrix"]["image"]
    assert attest["strategy"]["matrix"]["image"] == images
    assert attest["needs"] == "docker"
    assert attest["if"] == "${{ !cancelled() && needs.docker.result != 'skipped' }}"
    assert attest["strategy"]["fail-fast"] is False
    assert attest["permissions"] == {"id-token": "write", "attestations": "write"}
    for name, job in workflow["jobs"].items():
        if name != "attest":
            permissions = job.get("permissions", workflow["permissions"])
            # A string such as write-all would grant id-token too.
            assert isinstance(permissions, dict) and "id-token" not in permissions, name
    assert docker["outputs"] == {
        f"digest-{image}": f"${{{{ steps.digest.outputs.digest-{image} }}}}" for image in images}
    [push] = [step for step in docker["steps"]
              if str(step.get("uses", "")).startswith("docker/build-push-action@")]
    [digest] = [step for step in docker["steps"] if step.get("id") == "digest"]
    assert digest["env"] == {"IMAGE": "${{ matrix.image }}",
                             "DIGEST": f"${{{{ steps.{push['id']}.outputs.digest }}}}"}
    assert digest["run"] == 'echo "digest-$IMAGE=$DIGEST" >> "$GITHUB_OUTPUT"'
    check, step = attest["steps"]
    assert check["env"] == {"DIGEST": step["with"]["subject-digest"]}
    assert "exit 1" in check["run"]
    assert re.match(r"actions/attest@[0-9a-f]{40}$", step["uses"])
    assert step["with"] == {
        "subject-name": "docker.io/${{ env.IMAGE_PREFIX }}-${{ matrix.image }}",
        "subject-digest": "${{ needs.docker.outputs[format('digest-{0}', matrix.image)] }}"}
    readme = (root / "README.md").read_text(encoding="utf-8")
    repo = "hometinker12/radicale-oauth-webview"
    assert (f"gh attestation verify oci://docker.io/<image>@sha256:<digest> \\\n"
            f"  --repo {repo} \\\n"
            f"  --signer-workflow {repo}/.github/workflows/release.yml \\\n"
            f"  --source-ref refs/heads/main\n") in readme


def test_dependabot_leaves_dateutil_major_updates_alone():
    # pyproject.toml caps python-dateutil below 3 for calview's recurrence guard.
    root = Path(__file__).parent.parent
    config = yaml.safe_load((root / ".github/dependabot.yml").read_text(encoding="utf-8"))
    pip = [entry for entry in config["updates"] if entry["package-ecosystem"] == "pip"]
    assert sorted(entry["directory"] for entry in pip) == ["/", "/docker"]
    for entry in pip:
        assert {"dependency-name": "python-dateutil",
                "update-types": ["version-update:semver-major"]} in entry.get("ignore", []), \
            entry["directory"]


def test_ci_starts_the_compose_stack_it_builds():
    # CI starts the images built from the checkout, waits for both containers to be
    # healthy, checks the web app and a right and a wrong app password, and always
    # removes the stack. The app password is masked right after it is created.
    root = Path(__file__).parent.parent
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    release = yaml.safe_load((root / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["compose-smoke"]
    assert job["needs"] == "test"
    # Under the published name the local build would pass for the released images.
    assert job["env"]["IMAGE_PREFIX"] != release["env"]["IMAGE_PREFIX"]
    # Either key can keep a failed or skipped check from failing CI.
    assert "if" not in job and "continue-on-error" not in job
    assert not [step for step in job["steps"] if "continue-on-error" in step]
    # A step with an `if` can be skipped, so it doesn't count as a check.
    runs = [step["run"] for step in job["steps"] if "run" in step and "if" not in step]
    assert "docker compose up -d --build --wait --wait-timeout 120" in runs
    get = "docker compose exec -T web wget -q -O /dev/null http://127.0.0.1:8000/"
    assert [get + "healthz", get] in [run.splitlines() for run in runs]
    assert any("docker compose down" in step.get("run", "")
               for step in job["steps"] if step.get("if") == "always()")
    [login] = [run.splitlines() for run in runs if "radicale-apppass create" in run]
    # Nothing runs between creating the password and masking it.
    assert login[:2] == [
        "password=$(docker compose exec -T radicale /app/bin/radicale-apppass create smoke ci"
        " | sed -n 's/^password: //p')",
        'echo "::add-mask::$password"',
    ]
    assert 'test "$right" = 207' in login
    assert 'test "$wrong" = 401' in login


def test_release_publishes_the_platforms_ci_starts():
    # The release publishes amd64 and arm64 images, and CI builds and starts them on
    # a native runner of each. The release emulates arm64 with a privileged image in
    # the job that pushes: it is pinned by digest, its action by commit, neither
    # comes from the Actions cache, and it is set up before the builder and before the
    # Docker Hub login.
    root = Path(__file__).parent.parent
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    release = yaml.safe_load((root / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    steps = release["jobs"]["docker"]["steps"]
    uses = [str(step.get("uses", "")).split("@")[0] for step in steps]
    push = steps[uses.index("docker/build-push-action")]
    assert push["with"].get("platforms") == "linux/amd64,linux/arm64"
    job = workflow["jobs"]["compose-smoke"]
    assert job["strategy"]["matrix"] == {"runner": ["ubuntu-latest", "ubuntu-26.04-arm"]}
    assert job["runs-on"] == "${{ matrix.runner }}"
    assert uses.count("docker/setup-qemu-action") == 1
    at = uses.index("docker/setup-qemu-action")
    assert at < uses.index("docker/setup-buildx-action")
    assert at < uses.index("docker/login-action")
    qemu = steps[at]
    assert re.fullmatch(r"docker/setup-qemu-action@[0-9a-f]{40}", qemu["uses"])
    assert re.search(r"@sha256:[0-9a-f]{64}$", qemu["with"]["image"])
    assert qemu["with"]["platforms"] == "arm64"
    assert qemu["with"]["cache-image"] is False


def test_ci_runs_the_suite_on_windows():
    # The suite must pass on Linux and Windows: one extra job runs it on Windows
    # with the newest Python in the matrix and unpinned dependencies, a failure
    # there fails CI, and the image builds wait for it.
    root = Path(__file__).parent.parent
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["test"]
    matrix = job["strategy"]["matrix"]
    assert job["runs-on"] == "${{ matrix.os }}"
    # Without an `os` of its own in the matrix, the Windows entry would not add a
    # job: it would move the Linux job of that Python version to Windows.
    assert matrix["os"] == ["ubuntu-latest"]
    newest = max(matrix["python-version"], key=lambda v: tuple(map(int, v.split("."))))
    [windows] = [entry for entry in matrix["include"] if entry.get("os") == "windows-latest"]
    assert windows == {"os": "windows-latest", "python-version": newest}
    # Nothing may skip the job or a step on one runner, or ignore its failure.
    for item in [job, *job["steps"]]:
        assert "if" not in item and "continue-on-error" not in item
    # The whole suite, listing what it skips.
    runs = [step.get("run", "") for step in job["steps"]]
    assert [run for run in runs if run.startswith("pytest")] == ["pytest -q -rs"]
    # The install script is POSIX shell; Windows runners default to PowerShell.
    [install] = [step for step in job["steps"] if step.get("name") == "Install"]
    assert install["shell"] == "bash"
    assert workflow["jobs"]["docker-build"]["needs"] == "test"


def test_ci_checks_the_code_with_ruff():
    # A CI job runs `ruff check .` with the one ruff version that the lint extra pins,
    # as a local run does. Ruff's settings are the line length and the small rule set,
    # and no other config file replaces them for src/ or tests/.
    root = Path(__file__).parent.parent
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["lint"]
    # Nothing may skip the job or a step, ignore its failure or run it elsewhere.
    # With `needs`, a failure in the other job would skip this one.
    for item in [job, *job["steps"]]:
        assert "if" not in item and "continue-on-error" not in item
        assert "shell" not in item and "working-directory" not in item
    assert "needs" not in job
    assert "defaults" not in workflow and "defaults" not in job
    runs = [step["run"] for step in job["steps"] if "run" in step]
    assert runs[1:] == ["ruff check .", "mypy"]
    # Read as text: Python 3.10 has no tomllib.
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    lines = [line.strip() for line in pyproject.splitlines()]
    lines = [line for line in lines if line and not line.startswith("#")]
    # No other line names ruff, so no other table or dotted key adds a setting.
    pin, *tables = [line for line in lines if "ruff" in line]
    assert re.fullmatch(r'"ruff==[0-9]+\.[0-9]+\.[0-9]+",', pin)
    assert tables == ["[tool.ruff]", "[tool.ruff.lint]"]
    start = lines.index("[tool.ruff]")
    end = next((i for i in range(start, len(lines))
                if lines[i].startswith("[") and "ruff" not in lines[i]), len(lines))
    assert lines[start:end] == ["[tool.ruff]", "line-length = 115",
                                "[tool.ruff.lint]", 'select = ["E", "F", "B"]']
    # Ruff takes the config file nearest to the code, and ruff.toml before pyproject.toml.
    names = ["ruff.toml", ".ruff.toml"]
    assert not [name for name in names if (root / name).exists()]
    assert not [path for top in ("src", "tests") for name in [*names, "pyproject.toml"]
                for path in (root / top).rglob(name)]


def test_ci_type_checks_src_with_mypy():
    # The lint job runs a bare `mypy` with the web image's library versions and the
    # tools the lint extra pins. The config checks all of src/, also the bodies of functions
    # without annotations, as Python 3.10 on Linux, ignores missing types only for authlib,
    # and no other file replaces it.
    root = Path(__file__).parent.parent
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    runs = [step["run"] for step in workflow["jobs"]["lint"]["steps"] if "run" in step]
    assert runs[0].splitlines() == [
        "grep -oE '^[A-Za-z0-9_.-]+==[^ ]+' docker/requirements-web.txt > constraints.txt",
        'pip install -e ".[test,lint]" -c constraints.txt',
    ]
    assert runs[-1] == "mypy"
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    block = re.search(r"^lint = \[\n(.*?)^\]", pyproject, re.S | re.M).group(1)
    pins = dict(re.findall(r'^    "([a-z-]+)==([0-9.]+)",$', block, re.M))
    assert len(pins) == len(block.splitlines())
    assert set(pins) == {"ruff", "mypy", "types-defusedxml", "types-gunicorn",
                         "types-python-dateutil"}
    lines = [line.strip() for line in pyproject.splitlines()]
    lines = [line for line in lines if line and not line.startswith("#")]
    # No other line names mypy, so no other table or dotted key adds a setting.
    pin, *tables = [line for line in lines if "mypy" in line]
    assert re.fullmatch(r'"mypy==[0-9]+\.[0-9]+\.[0-9]+",', pin)
    assert tables == ["[tool.mypy]", "[[tool.mypy.overrides]]"]
    start = lines.index("[tool.mypy]")
    end = lines.index("[tool.pytest.ini_options]")
    assert lines[start:end] == [
        "[tool.mypy]", 'files = ["src"]', 'python_version = "3.10"', 'platform = "linux"',
        "check_untyped_defs = true",
        "[[tool.mypy.overrides]]", 'module = ["authlib.*"]', "ignore_missing_imports = true"]
    # mypy takes either of these before pyproject.toml.
    assert not [name for name in ("mypy.ini", ".mypy.ini") if (root / name).exists()]


def test_image_scan_ignore_entries_have_a_reason_and_an_expiry():
    # An exception from the image scan says why and ends by itself: Trivy keeps one
    # without expired_at for good. The date is not compared with today; the scan
    # does that.
    root = Path(__file__).parent.parent
    ignore = yaml.safe_load((root / ".trivyignore.yaml").read_text(encoding="utf-8"))
    # The list stays, empty when nothing is left out.
    assert isinstance(ignore["vulnerabilities"], list)
    for entry in [entry for section in ignore.values() for entry in section]:
        assert entry.get("id"), entry
        assert str(entry.get("statement") or "").strip(), entry
        assert type(entry.get("expired_at")) is date, entry


@pytest.mark.parametrize("image", ["radicale", "web"])
def test_images_upgrade_alpine_packages_instead_of_ignoring_them(image):
    # The pinned base images hold a busybox and an SQLite library with fixed
    # vulnerabilities. The shipped stage upgrades them, unpinned, while still root,
    # and the scan's ignore list leaves none of them out. An entry there without
    # purls would cover every package, so each one has to name its packages.
    root = Path(__file__).parent.parent
    text = (root / "docker" / f"{image}.Dockerfile").read_text(encoding="utf-8")
    final = re.split(r"^FROM\s", text.replace("\\\n", " "), flags=re.M)[-1]
    steps = [shlex.split(line) for line in final.splitlines()
             if line.startswith(("USER ", "RUN "))]
    packages = ["busybox", "busybox-binsh", "ssl_client", "sqlite-libs"]
    upgrade = ["RUN", "apk", "upgrade", "--no-cache", *packages]
    assert upgrade in steps
    before = [step[1] for step in steps[:steps.index(upgrade)] if step[0] == "USER"]
    # The Radicale base image's user is radicale; python:alpine's is already root.
    assert before[-1:] == {"radicale": ["root"], "web": []}[image]
    # Each image still ends as its own user, not as root.
    users = [step[1] for step in steps if step[0] == "USER"]
    assert users[-1] == image
    ignore = yaml.safe_load((root / ".trivyignore.yaml").read_text(encoding="utf-8"))
    entries = [entry for section in ignore.values() for entry in section]
    for entry in entries:
        assert entry.get("purls"), entry
    # A purl's version and qualifiers only narrow which builds of a package it covers.
    ignored = {re.split(r"[@?]", purl)[0] for entry in entries for purl in entry["purls"]}
    assert not ignored & {f"pkg:apk/alpine/{name}" for name in packages}


@pytest.mark.parametrize("image", ["radicale", "web"])
def test_images_remove_pip_instead_of_ignoring_its_setuptools(image):
    # pip carries a copy of setuptools' pkg_resources that the scan reports
    # (CVE-2025-47273). The shipped image gets no pip, nor the wheel ensurepip would
    # bring one back from, and the ignore list no longer leaves the finding out.
    root = Path(__file__).parent.parent
    text = (root / "docker" / f"{image}.Dockerfile").read_text(encoding="utf-8")
    stages = re.split(r"^FROM\s", text.replace("\\\n", " "), flags=re.M)[1:]
    *earlier, final = [
        [shlex.split(command) for line in stage.splitlines() if line.startswith("RUN ")
         for command in line[4:].split("&&")]
        for stage in stages]
    uninstall = ["-m", "pip", "uninstall", "-y", "pip"]
    removals = [["/usr/local/bin/python", *uninstall],
                ["rm", "-r", "/usr/local/lib/python3.*/ensurepip/_bundled"]]
    if image == "radicale":
        removals.insert(0, ["/app/bin/python", *uninstall])
    # Commands that can install pip: ones that name pip or ensurepip, and `-m venv`,
    # which runs ensurepip.
    def naming_pip(commands):
        return [command for command in commands
                if re.search(r"\bpip\b|ensurepip|-m ?venv\b", " ".join(command))]

    if image == "web":
        # /venv is copied from the build stage, so it has to lose pip there, and
        # nothing there may put it back.
        uninstall_venv = ["/venv/bin/pip", "uninstall", "-y", "setuptools", "pip"]
        assert naming_pip(earlier[-1])[-1] == uninstall_venv
    # The last such commands in the shipped stage, so none installs it again.
    assert naming_pip(final)[-len(removals):] == removals
    ignore = yaml.safe_load((root / ".trivyignore.yaml").read_text(encoding="utf-8"))
    ids = [entry["id"] for section in ignore.values() for entry in section]
    assert "CVE-2025-47273" not in ids


def test_ci_and_a_weekly_run_scan_both_images():
    # The scan is a CI job, so release.yml waits for it, and also runs weekly. It
    # fails on HIGH and CRITICAL findings that have a fix, with a scanner pinned by
    # digest, the repository's ignore list and read-only permissions.
    root = Path(__file__).parent.parent
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    scan = yaml.safe_load((root / ".github/workflows/scan.yml").read_text(encoding="utf-8"))
    # No `if` or `continue-on-error`, which could keep a finding from failing CI.
    assert workflow["jobs"]["scan"] == {"needs": "test", "uses": "./.github/workflows/scan.yml"}
    # PyYAML reads the key `on` as the boolean True.
    triggers = scan[True]
    assert "workflow_call" in triggers
    [schedule] = triggers["schedule"]
    # One minute of one hour of one weekday.
    assert re.fullmatch(r"\d+ \d+ \* \* [0-6]", schedule["cron"])
    assert scan["permissions"] == {"contents": "read"}
    [job] = scan["jobs"].values()
    assert "permissions" not in job
    assert job["strategy"]["matrix"] == {"image": ["radicale", "web"]}
    for item in [job, *job["steps"]]:
        assert "if" not in item and "continue-on-error" not in item
        assert "shell" not in item
    # Nor another shell, which could ignore the scan's exit status.
    assert "defaults" not in scan and "defaults" not in job
    runs = [step.get("run", "") for step in job["steps"]]
    assert ("docker build -f docker/${{ matrix.image }}.Dockerfile"
            " -t scan/${{ matrix.image }}:ci .") in runs
    [step] = [step for step in job["steps"] if "TRIVY_IMAGE" in step.get("env", {})]
    assert re.search(r"@sha256:[0-9a-f]{64}$", step["env"]["TRIVY_IMAGE"])
    # The whole script: an added pipe, command or option could turn the scan off,
    # narrow it, run another image or turn the scanner's exit status into success.
    script = step["run"].replace("\\\n", " ")
    assert [" ".join(line.split()) for line in script.splitlines()] == [
        'mkdir "$RUNNER_TEMP/scan"',
        'docker save scan/${{ matrix.image }}:ci -o "$RUNNER_TEMP/scan/image.tar"',
        'docker run --rm -v "$RUNNER_TEMP/scan:/scan:ro"'
        ' -v "$PWD/.trivyignore.yaml:/trivyignore.yaml:ro"'
        ' "$TRIVY_IMAGE" image --input /scan/image.tar --scanners vuln'
        ' --severity HIGH,CRITICAL --ignore-unfixed --ignorefile /trivyignore.yaml'
        ' --exit-code 1 --no-progress',
    ]


DEFAULT_RADICALE = "hometinker12/radicale-oauth-webview-radicale"
DEFAULT_WEB = "hometinker12/radicale-oauth-webview-web"


@pytest.mark.parametrize("env, radicale, web", [
    ({}, f"{DEFAULT_RADICALE}:latest", f"{DEFAULT_WEB}:latest"),
    ({"IMAGE_PREFIX": "radicale-oauth-webview", "IMAGE_TAG": "9.9.9"},
     "radicale-oauth-webview-radicale:9.9.9", "radicale-oauth-webview-web:9.9.9"),
    ({"RADICALE_IMAGE": "example.com/r@sha256:" + "a" * 64, "IMAGE_TAG": "9.9.9"},
     "example.com/r@sha256:" + "a" * 64, f"{DEFAULT_WEB}:9.9.9"),
    ({"WEB_IMAGE": "example.com/w:1.0@sha256:" + "b" * 64},
     f"{DEFAULT_RADICALE}:latest", "example.com/w:1.0@sha256:" + "b" * 64),
    ({"RADICALE_IMAGE": "", "WEB_IMAGE": ""}, f"{DEFAULT_RADICALE}:latest", f"{DEFAULT_WEB}:latest"),
], ids=["defaults", "prefix-and-tag", "radicale-digest", "web-digest", "empty-override"])
def test_compose_image_overrides(tmp_path, env, radicale, web):
    # RADICALE_IMAGE and WEB_IMAGE replace IMAGE_PREFIX and IMAGE_TAG for one image;
    # unset or empty, the prefix and tag still choose it.
    def unavailable(reason):
        # The CI test job has Compose, so it must not skip this silently.
        (pytest.fail if os.environ.get("CI", "").lower() in ("1", "true") else pytest.skip)(reason)

    if shutil.which("docker") is None:
        unavailable("the docker CLI is not installed")
    try:
        version = subprocess.run(["docker", "compose", "version"], capture_output=True,
                                 timeout=60)
    except subprocess.TimeoutExpired:
        unavailable("docker compose version timed out")
    if version.returncode != 0:
        unavailable("the docker compose plugin is not installed")
    shutil.copy(Path(__file__).parent.parent / "compose.yaml", tmp_path / "compose.yaml")
    (tmp_path / "shared.env").write_text("", encoding="utf-8")
    (tmp_path / "web.env").write_text("", encoding="utf-8")
    drop = {"IMAGE_PREFIX", "IMAGE_TAG", "RADICALE_IMAGE", "WEB_IMAGE", "PROXY_NETWORK"}
    proc_env = {k: v for k, v in os.environ.items()
                if k not in drop and not k.startswith("COMPOSE_")}
    proc_env.update(env)
    result = subprocess.run(
        ["docker", "compose", "--project-directory", str(tmp_path),
         "-f", str(tmp_path / "compose.yaml"), "config", "--format", "json"],
        capture_output=True, text=True, env=proc_env, timeout=60)
    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    assert services["radicale"]["image"] == radicale
    assert services["web"]["image"] == web


def _csrf_state(app):
    """Everything a POST route of the app can change, for user alice."""
    store = app.test_store
    return {
        "passwords": store.list("alice", include_revoked=True),
        "settings": store.get_settings("alice"),
        "hidden": store.hidden_calendars("alice"),
        "session_key": store.session_key("alice"),
        "collections": [(x.id, x.name, x.color) for x in dav_for(app).list_collections()],
        "items": _task_items(app),
        "events": _stored_events(dav_for(app)),
    }


def _stored_events(client):
    """name -> text of every item in the user's calendars."""
    return {name: client.get_item(x, name) for x in client.list_collections() if x.events
            for name, _ in client.events(x, None, None)}


def _calendar_id(app):
    return next(x.id for x in dav_for(app).list_collections() if x.events)


def _task_items(app, user="alice"):
    """name -> text of every item in the user's task lists."""
    client = dav_for(app, user)
    return {name: ics for x in client.list_collections() if x.tasks
            for name, ics in client.todos(x)}


def _task_list_id(app):
    return next(x.id for x in dav_for(app).list_collections() if x.tasks)


def _event_etag(name):
    def etag(app):
        client = dav_for(app)
        return client.get_item_with_etag(client.get_collection(_calendar_id(app)), name)[1]
    return etag


def _task_etag(name):
    def etag(app):
        client = dav_for(app)
        coll = client.get_collection(_task_list_id(app))
        return client.get_item_with_etag(coll, name)[1]
    return etag


# Every POST route: the form fields of a valid request, and the part of the
# state that request changes. A field "<collection_id>" is sent as Home's id. One
# that is a function of the app is filled in once the test's data exists; if that
# gives another function, it is called for each request, as an upload can be read
# only once.
CSRF_ROUTES = {
    "/logout": ({}, "session_key"),
    "/calendar/visibility": ({"listed": "<collection_id>", "from": "month", "at": "2026-11"},
                             "hidden"),
    "/settings/collections": ({"kind": "calendar", "name": "Work", "color": "#00ff00"},
                              "collections"),
    "/settings/collections/<collection_id>": ({"name": "Renamed", "color": "#0000ff"},
                                              "collections"),
    "/settings/collections/<collection_id>/delete": ({"confirm_name": "Home"}, "collections"),
    "/settings/import": ({"name": "Imported",
                          "file": lambda app: lambda: (io.BytesIO(vcard("a").encode()), "a.vcf")},
                         "collections"),
    "/settings/app-passwords": ({"label": "Phone"}, "passwords"),
    "/settings/app-passwords/<entry_id>/revoke": ({}, "passwords"),
    "/settings/preferences": ({"timezone": "Asia/Tokyo", "week_start": "0", "clock": "24"},
                              "settings"),
    "/tasks/complete": ({"c": _task_list_id, "i": "open.ics", "etag": _task_etag("open.ics")},
                        "items"),
    "/tasks/reopen": ({"c": _task_list_id, "i": "done.ics", "etag": _task_etag("done.ics")},
                      "items"),
    "/event/new": ({"c": _calendar_id, "tz": "UTC", "title": "Lunch",
                    "start_date": "2026-11-27", "start_time": "12:00",
                    "end_date": "2026-11-27", "end_time": "13:00"}, "events"),
    "/event/edit": ({"c": _calendar_id, "i": "e1.ics", "etag": _event_etag("e1.ics"),
                     "tz": "UTC", "title": "Lunch", "start_date": "2026-11-27",
                     "start_time": "20:00", "end_date": "2026-11-27", "end_time": "21:00"},
                    "events"),
    "/event/delete": ({"c": _calendar_id, "i": "e1.ics", "etag": _event_etag("e1.ics")},
                      "events"),
}


# Besides GET, HEAD and OPTIONS, the only verbs the app routes are POST and
# PROPFIND on the two /.well-known redirects.
OTHER_METHODS = {"/.well-known/caldav": {"PROPFIND"}, "/.well-known/carddav": {"PROPFIND"}}


def _filled(form):
    return {k: v() if callable(v) else v for k, v in form.items()}


def test_csrf_routes_cover_every_post_route(app):
    rules = list(app.url_map.iter_rules())
    assert {r.rule for r in rules if "POST" in r.methods} == set(CSRF_ROUTES)
    for r in rules:
        if "POST" in r.methods:
            assert r.methods <= {"POST", "OPTIONS"}, r.rule
        else:
            # A GET, PUT, PATCH or DELETE route would skip the POST-only check.
            extra = r.methods - {"GET", "HEAD", "OPTIONS"}
            assert extra <= OTHER_METHODS.get(r.rule, set()), r.rule


def _post_as(c, url, form, encoding):
    form = _filled(form)
    if encoding == "multipart":
        return c.post(url, data=form, content_type="multipart/form-data")
    if encoding == "text":
        return c.post(url, data=urlencode(form), content_type="text/plain")
    return c.post(url, data=form)


# "to" and "tokk" share a prefix with the session's token "tok"; "TOK" differs
# by case only.
@pytest.mark.parametrize("rule", sorted(CSRF_ROUTES))
def test_csrf_required_on_every_post(app, rule):
    data, changed = CSRF_ROUTES[rule]
    c = signed_in(app)
    make_calendar(c, "Home")
    entry, _ = app.test_store.create("alice", "Laptop")
    home = dav_for(app).list_collections()[0]
    dav_for(app).put_item(home, "e1.ics", EVENT)
    make_calendar(c, "Tasks", "tasks")
    client = dav_for(app)
    lst = client.get_collection(_task_list_id(app))
    client.put_item(lst, "open.ics", TODO)
    client.put_item(lst, "done.ics", TODO.replace("UID:t1", "UID:t2").replace(
        "END:VTODO", "STATUS:COMPLETED\r\nEND:VTODO"))
    data = {key: value(app) if callable(value) else value for key, value in data.items()}
    url = rule.replace("<collection_id>", home.id).replace("<entry_id>", entry.id)
    data = {k: home.id if v == "<collection_id>" else v for k, v in data.items()}
    before = _csrf_state(app)

    # The token goes missing, wrong or near-miss, in every body encoding, or
    # sits in the query string, where only a form field counts.
    attempts = [(url, form, token) for form, token in
                [(dict(data), "missing")] + [({**data, "csrf": t}, t)
                                             for t in ("bad", "to", "tokk", "TOK")]]
    attempts.append((url + "?csrf=tok", dict(data), "query"))
    for target, form, label in attempts:
        for encoding in ("urlencoded", "multipart", "text"):
            if label == "query" and encoding == "text":
                continue
            r = _post_as(c, target, form, encoding)
            assert r.status_code == 400 and b"Your session expired" in r.data, (label, encoding)
            assert _csrf_state(app) == before, (label, encoding)
    with c.session_transaction() as s:
        assert s["user"] == "alice"  # the refused requests ended nothing

    # Reading the page behind a route must not change anything either.
    c.get(url)
    assert _csrf_state(app) == before

    # Control: the same request with the right token does change the state.
    r = c.post(url, data=_filled({**data, "csrf": "tok"}))
    assert r.status_code == (200 if rule == "/settings/app-passwords" else 302)
    after = _csrf_state(app)
    assert after[changed] != before[changed]


# "tök" is a different token of the same length; "toké" is the session's token
# "tok" plus a non-ASCII letter, so a comparison that drops non-ASCII characters
# would wrongly accept it.
@pytest.mark.parametrize("token", ["tök", "toké"])
def test_non_ascii_csrf_token_is_refused_not_an_error(app, token):
    c = signed_in(app)
    r = c.post("/settings/app-passwords", data={"label": "Phone", "csrf": token})
    assert r.status_code == 400 and b"Your session expired" in r.data
    assert app.test_store.list("alice") == []


# -- collections ------------------------------------------------------------

def test_create_edit_delete_collections(app):
    c = signed_in(app)
    make_calendar(c, "Family", "calendar", "#00aa00")
    make_calendar(c, "Chores", "tasks")
    make_calendar(c, "People", "addressbook")
    colls = {x.name: x for x in dav_for(app).list_collections()}
    assert set(colls) == {"Family", "Chores", "People"}
    assert colls["Family"].events and not colls["Family"].tasks and colls["Family"].color == "#00aa00"
    assert colls["Chores"].tasks and not colls["Chores"].events
    assert colls["People"].contacts

    fam = colls["Family"]
    assert c.post(f"/settings/collections/{fam.id}",
                  data={"csrf": "tok", "name": "Our family", "color": "#123456"}).status_code == 302
    fam = dav_for(app).get_collection(fam.id)
    assert fam.name == "Our family" and fam.color == "#123456"

    # wrong confirmation name: nothing deleted
    c.post(f"/settings/collections/{fam.id}/delete", data={"csrf": "tok", "confirm_name": "nope"})
    assert dav_for(app).get_collection(fam.id) is not None
    c.post(f"/settings/collections/{fam.id}/delete", data={"csrf": "tok", "confirm_name": "Our family"})
    assert dav_for(app).get_collection(fam.id) is None


def stored_collections(app):
    return [(x.id, x.name, x.color) for x in dav_for(app).list_collections()]


@pytest.mark.parametrize("name", ["a\x01b", "a\x00b", "a\x7fb", "a\x9fb", "a\ufffeb", "a\uffffb"],
                         ids=["c0", "nul", "del", "c1", "fffe", "ffff"])
def test_control_characters_in_a_collection_name_are_refused(app, name):
    c = signed_in(app)
    make_calendar(c, "Home")
    before = stored_collections(app)
    (cid, _, _), = before

    for url, data in (("/settings/collections", {"kind": "calendar"}),
                      (f"/settings/collections/{cid}", {})):
        r = c.post(url, data={"csrf": "tok", "name": name, "color": "#0000ff", **data})
        assert r.status_code == 400, url
        assert "Names can&#39;t contain control characters." in r.get_data(as_text=True)
        assert stored_collections(app) == before


@pytest.mark.parametrize("typed, stored", [
    ("\U0001F468\u200d\U0001F469 \u0421\u0435\u043c\u044c\u044f \u5bb6\u65cf",
     "\U0001F468\u200d\U0001F469 \u0421\u0435\u043c\u044c\u044f \u5bb6\u65cf"),
    ("a\tb\r\nc", "a b c"),
], ids=["emoji-and-other-scripts", "tabs-and-line-breaks"])
def test_collection_name_that_is_not_refused(app, typed, stored):
    c = signed_in(app)
    make_calendar(c, typed)
    (cid, name, _), = stored_collections(app)
    assert name == stored

    make_calendar(c, "Other")
    other, = [x for x in stored_collections(app) if x[0] != cid]
    r = c.post(f"/settings/collections/{other[0]}",
               data={"csrf": "tok", "name": typed + " 2", "color": "#0000ff"})
    assert r.status_code == 302
    assert dav_for(app).get_collection(other[0]).name == stored + " 2"


def renamed_calendar(app, c, name):
    """A calendar named as another client can name it; the web form would tidy the name."""
    make_calendar(c, "Tmp")
    client = dav_for(app)
    coll, = client.list_collections()
    client.update_collection(coll, name, None)
    return client.get_collection(coll.id)


def name_on_edit_page(c, coll):
    page = c.get(f"/settings/collections/{coll.id}").get_data(as_text=True)
    return html.unescape(re.search(r'name="name"[^>]* value="([^"]*)"', page).group(1))


@pytest.mark.parametrize("name", ["a\x7fb", "a\x9fb", "a\x7f  b"],
                         ids=["del", "c1", "del-and-repeated-spaces"])
def test_color_can_change_when_the_stored_name_has_a_control_character(app, caplog, name):
    c = signed_in(app)
    coll = renamed_calendar(app, c, name)
    url = f"/settings/collections/{coll.id}"
    shown = name_on_edit_page(c, coll)
    assert shown == name

    r = c.post(url, data={"csrf": "tok", "name": shown, "color": "#123456"})
    assert r.status_code == 302
    assert stored_collections(app) == [(coll.id, name, "#123456")]
    assert "collection-rename" not in caplog.text  # the name was left as it is

    r = c.post(url, data={"csrf": "tok", "name": shown + " 2", "color": "#0000ff"})
    assert r.status_code == 400
    assert stored_collections(app) == [(coll.id, name, "#123456")]


def test_address_book_with_a_control_character_in_its_name_can_be_saved(app):
    c = signed_in(app)
    assert c.post("/settings/collections", data={
        "csrf": "tok", "kind": "addressbook", "name": "Tmp"}).status_code == 302
    client = dav_for(app)
    coll, = client.list_collections()
    client.update_collection(coll, "a\x7fb", None)

    r = c.post(f"/settings/collections/{coll.id}",
               data={"csrf": "tok", "name": name_on_edit_page(c, coll)})
    assert r.status_code == 302
    assert dav_for(app).get_collection(coll.id).name == "a\x7fb"


@pytest.mark.parametrize("name", ["A  B", "A\n \tB", "   "],
                         ids=["repeated-spaces", "line-break", "only-whitespace"])
def test_collection_is_deletable_by_typing_the_name_the_page_shows(app, name):
    c = signed_in(app)
    coll = renamed_calendar(app, c, name)
    url = f"/settings/collections/{coll.id}/delete"
    page = c.get(url).get_data(as_text=True)
    strong = re.search(r"Type <strong>(.*?)</strong> to confirm", page, re.S).group(1)
    # What a browser displays: each run of ASCII whitespace as one space.
    shown = re.sub(r"[ \t\n\f\r]+", " ", html.unescape(strong)).strip()
    assert shown == ("A B" if name.strip() else coll.id)

    assert c.post(url, data={"csrf": "tok", "confirm_name": shown}).status_code == 302
    assert dav_for(app).get_collection(coll.id) is None


def test_collection_is_deletable_by_typing_its_repeated_spaces(app):
    c = signed_in(app)
    coll = renamed_calendar(app, c, "A  B")

    r = c.post(f"/settings/collections/{coll.id}/delete", data={"csrf": "tok", "confirm_name": "A  B"})
    assert r.status_code == 302
    assert dav_for(app).get_collection(coll.id) is None


def test_wrong_confirmation_deletes_nothing(app):
    c = signed_in(app)
    coll = renamed_calendar(app, c, "A  B")
    dav_for(app).put_item(coll, "e1.ics", EVENT)

    for typed in ("AB", "a b", ""):
        r = c.post(f"/settings/collections/{coll.id}/delete",
                   data={"csrf": "tok", "confirm_name": typed}, follow_redirects=True)
        assert b"nothing was deleted" in r.data
    assert "SUMMARY:Dentist" in dav_for(app).get_item(coll, "e1.ics")


def test_export_gives_each_kind_of_collection_as_a_file(app, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            # New Year's Day in Tokyo, still December 31 in New York and in UTC.
            return datetime(2026, 12, 31, 20, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(web, "datetime", Clock)
    monkeypatch.setattr(web, "time_now", lambda: int(time.time()))  # for the session's age
    c = signed_in(app)
    app.test_store.save_settings("alice", UserSettings("Asia/Tokyo", 6, False))
    # A name that would end the filename parameter if it got into the header.
    make_calendar(c, 'x-evil"; filename="bad.exe \u00e9')
    make_calendar(c, "Chores", "tasks")
    make_calendar(c, "People", "addressbook")
    client = dav_for(app)
    colls = client.list_collections()
    cal = next(x for x in colls if x.events)
    lst = next(x for x in colls if x.tasks)
    book = next(x for x in colls if x.contacts)
    client.put_item(cal, "e1.ics", EVENT)
    client.put_item(cal, "e2.ics", EVENT.replace("UID:e1", "UID:e2").replace("Dentist", "Lunch"))
    client.put_item(lst, "t1.ics", TODO)
    client.put_item(lst, "t2.ics", TODO.replace("UID:t1", "UID:t2").replace("milk", "bread"))
    for uid, name in (("c1", "Carol Example"), ("c2", "Dan Example")):
        client._request("PUT", f"{book.href}{uid}.vcf",
                        f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:{name}\r\n"
                        "N:Example;;;;\r\nEND:VCARD\r\n".encode(),
                        ok=(201, 204), content_type="text/vcard; charset=utf-8")

    settings = c.get("/settings").data
    for coll, content_type, filename, held in (
            (cal, "text/calendar", "calendar-2027-01-01.ics",
             [b"BEGIN:VCALENDAR", b"SUMMARY:Dentist", b"SUMMARY:Lunch"]),
            (lst, "text/calendar", "calendar-2027-01-01.ics",
             [b"BEGIN:VCALENDAR", b"SUMMARY:Buy milk", b"SUMMARY:Buy bread"]),
            (book, "text/vcard", "contacts-2027-01-01.vcf",
             [b"BEGIN:VCARD", b"FN:Carol Example", b"FN:Dan Example"])):
        url = f"/settings/collections/{coll.id}/export"
        assert f'<a href="{url}">Export</a>'.encode() in settings
        r = c.get(url)
        assert r.status_code == 200
        assert r.headers["Content-Type"] == content_type + "; charset=utf-8"
        assert r.headers["Content-Disposition"] == f'attachment; filename="{filename}"'
        assert r.headers["X-Content-Type-Options"] == "nosniff"
        assert r.headers["Cache-Control"] == "no-store"
        assert not any("evil" in value or "bad.exe" in value for _, value in r.headers)
        assert r.data.startswith(held[0])
        for text in held:
            assert text in r.data, (filename, text)


def test_radicale_requests_ignore_proxy_settings(app, monkeypatch):
    # A proxy from the environment would receive every request to Radicale that
    # NO_PROXY doesn't exclude, Authorization header included.
    proxy = socket.socket()
    proxy.bind(("127.0.0.1", 0))
    proxy.listen()
    seen = []

    def accept():
        while True:
            try:
                conn, _ = proxy.accept()
            except OSError:
                return
            try:
                seen.append(conn.recv(4096))
            except OSError:
                seen.append(b"")
            conn.close()

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{proxy.getsockname()[1]}"
    try:
        with monkeypatch.context() as m:
            for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
                m.setenv(name, url)
            for name in ("NO_PROXY", "no_proxy"):
                m.delenv(name, raising=False)
            c = signed_in(app)
            make_calendar(c, "Family")
            c.get("/settings")  # shows the "Created" message
            r = c.get("/settings")
            assert r.status_code == 200 and b"Family" in r.data
    finally:
        try:
            proxy.shutdown(socket.SHUT_RDWR)  # wakes accept() on Linux; close() does on Windows
        except OSError:
            pass
        proxy.close()
        thread.join(5)
    assert seen == []
    assert [x.name for x in dav_for(app).list_collections()] == ["Family"]


def test_radicale_requests_keep_ca_bundle_from_environment(monkeypatch):
    # With trust_env off, requests uses session.verify for every request
    # (DavClient never passes verify= itself), so this is what TLS checks against.
    def verify():
        return DavClient("https://dav.example.com", "alice", "x").session.verify

    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    monkeypatch.delenv("CURL_CA_BUNDLE", raising=False)
    assert verify() is True
    monkeypatch.setenv("CURL_CA_BUNDLE", "/etc/ssl/curl-ca.pem")
    assert verify() == "/etc/ssl/curl-ca.pem"
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/etc/ssl/internal-ca.pem")
    assert verify() == "/etc/ssl/internal-ca.pem"


MULTISTATUS = b'<?xml version="1.0"?><multistatus xmlns="DAV:"></multistatus>'


@pytest.mark.parametrize("status", [302, 307])
@pytest.mark.parametrize("call", ["list", "put"])
def test_dav_client_does_not_follow_redirects(status, call):
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _handle(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            if self.path.startswith("/elsewhere"):
                seen.append((self.command, self.path, self.headers.get("Authorization")))
                self.send_response(204 if self.command == "PUT" else 207)
                body = MULTISTATUS if self.command != "PUT" else b""
            else:
                self.send_response(status)
                self.send_header("Location", "/elsewhere" + self.path)
                body = b""
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_PUT = do_PROPFIND = _handle

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = DavClient(f"http://127.0.0.1:{server.server_port}", "alice", "secret")
        coll = SimpleNamespace(href="/alice/cal/")
        error = None
        try:
            if call == "list":
                client.list_collections()
            else:
                client.put_item(coll, "a.ics", "BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n")
        except DavError as e:
            error = e
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    assert seen == []
    assert error is not None and "redirect" in str(error)


def test_dav_export_waits_longer_than_other_requests():
    body = b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n"
    release = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_PROPFIND(self):
            release.wait(10)  # no answer while the client is waiting

        def do_GET(self):
            time.sleep(0.6)  # longer than the client's own timeout
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = DavClient(f"http://127.0.0.1:{server.server_port}", "alice", "secret",
                           timeout=0.2)
        with pytest.raises(DavError, match="Timeout"):
            client.list_collections()
        release.set()
        assert client.export_collection(SimpleNamespace(href="/alice/cal/")) == body
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_dav_export_allows_60_seconds_and_other_requests_15(monkeypatch):
    seen = {}

    def request(self, method, url, **kwargs):
        seen[method] = kwargs["timeout"]
        return SimpleNamespace(status_code=207 if method == "PROPFIND" else 200,
                               content=b'<multistatus xmlns="DAV:"/>')

    monkeypatch.setattr(requests.Session, "request", request)
    client = DavClient("http://192.0.2.1", "alice", "secret")
    client.list_collections()
    client.export_collection(SimpleNamespace(href="/alice/cal/"))
    assert seen == {"PROPFIND": 15, "GET": 60}


def test_dav_import_puts_only_a_new_path_and_allows_120_seconds(monkeypatch):
    seen = []

    def request(self, method, url, **kwargs):
        seen.append((method, url, kwargs["headers"].get("If-None-Match"), kwargs["timeout"]))
        return SimpleNamespace(status_code=201)

    monkeypatch.setattr(requests.Session, "request", request)
    client = DavClient("http://192.0.2.1", "alice", "secret")
    ids = [client.import_collection(b"x", True, False).id for _ in range(2)]
    assert ids[0] != ids[1]
    assert seen == [("PUT", f"http://192.0.2.1/alice/{cid}/", "*", 120) for cid in ids]


def _one_event(app):
    """alice's client and calendar, holding EVENT as e1.ics."""
    make_calendar(signed_in(app))
    client = dav_for(app)
    coll = client.list_collections()[0]
    client.put_item(coll, "e1.ics", EVENT)
    return client, coll


def test_dav_put_without_etag_does_not_overwrite(app):
    client, coll = _one_event(app)
    with pytest.raises(DavConflict) as e:
        client.put_item(coll, "e1.ics", EVENT.replace("Dentist", "Second"))
    assert e.value.status == 412
    assert "SUMMARY:Dentist" in client.get_item(coll, "e1.ics")


def test_dav_put_with_current_etag_saves(app):
    client, coll = _one_event(app)
    for summary in ("Second", "Third"):
        _, etag = client.get_item_with_etag(coll, "e1.ics")
        client.put_item(coll, "e1.ics", EVENT.replace("Dentist", summary), etag)
        assert f"SUMMARY:{summary}" in client.get_item(coll, "e1.ics")


def test_dav_put_with_stale_etag_keeps_the_other_version(app):
    client, coll = _one_event(app)
    _, etag = client.get_item_with_etag(coll, "e1.ics")
    client.put_item(coll, "e1.ics", EVENT.replace("Dentist", "From-the-phone"), etag)
    with pytest.raises(DavConflict):
        client.put_item(coll, "e1.ics", EVENT.replace("Dentist", "From-the-web"), etag)
    assert "SUMMARY:From-the-phone" in client.get_item(coll, "e1.ics")


def test_dav_delete_with_current_etag_removes_item(app):
    client, coll = _one_event(app)
    _, etag = client.get_item_with_etag(coll, "e1.ics")
    client.delete_item(coll, "e1.ics", etag)
    with pytest.raises(DavNotFound):
        client.get_item(coll, "e1.ics")


def test_dav_delete_with_stale_etag_keeps_item(app):
    client, coll = _one_event(app)
    _, etag = client.get_item_with_etag(coll, "e1.ics")
    client.put_item(coll, "e1.ics", EVENT.replace("Dentist", "From-the-phone"), etag)
    with pytest.raises(DavConflict):
        client.delete_item(coll, "e1.ics", etag)
    assert "SUMMARY:From-the-phone" in client.get_item(coll, "e1.ics")


def test_dav_write_to_a_deleted_item_is_a_conflict(app):
    client, coll = _one_event(app)
    _, etag = client.get_item_with_etag(coll, "e1.ics")
    client.delete_item(coll, "e1.ics", etag)
    with pytest.raises(DavConflict):
        client.delete_item(coll, "e1.ics", etag)
    with pytest.raises(DavConflict):
        client.put_item(coll, "e1.ics", EVENT, etag)
    with pytest.raises(DavNotFound):  # the refused PUT did not bring it back
        client.get_item(coll, "e1.ics")


_ETAG = '"' + "a" * 64 + '"'  # well formed, as Radicale sends one


@pytest.mark.parametrize("etag", ["", "*", "abc", "W/" + _ETAG, _ETAG + "\n",
                                  _ETAG + "\r\nX: y", _ETAG + ", *"])
def test_dav_writes_refuse_an_etag_not_in_radicales_form(app, etag):
    client, coll = _one_event(app)
    with pytest.raises(ValueError):
        client.put_item(coll, "e1.ics", EVENT.replace("Dentist", "Second"), etag)
    with pytest.raises(ValueError):
        client.delete_item(coll, "e1.ics", etag)
    assert "SUMMARY:Dentist" in client.get_item(coll, "e1.ics")


@pytest.mark.parametrize("item", ["", ".", "..", "a/b"])
def test_dav_writes_refuse_bad_item_names(app, item):
    client, coll = _one_event(app)
    _, etag = client.get_item_with_etag(coll, "e1.ics")
    with pytest.raises(ValueError):
        client.put_item(coll, item, EVENT.replace("Dentist", "Second"))
    with pytest.raises(ValueError):
        client.delete_item(coll, item, etag)
    assert client.get_collection(coll.id) is not None
    assert "SUMMARY:Dentist" in client.get_item(coll, "e1.ics")


def test_dav_put_of_a_taken_uid_is_not_a_conflict(app):
    # Reloading the page would not help, so it must not get the conflict page.
    client, coll = _one_event(app)
    with pytest.raises(DavError) as e:
        client.put_item(coll, "other.ics", EVENT)
    assert not isinstance(e.value, DavConflict) and e.value.status == 409
    # Nor when replacing an unchanged item with one that takes another's UID.
    client.put_item(coll, "e2.ics", EVENT.replace("UID:e1", "UID:e2"))
    _, etag = client.get_item_with_etag(coll, "e2.ics")
    with pytest.raises(DavError) as e:
        client.put_item(coll, "e2.ics", EVENT, etag)
    assert not isinstance(e.value, DavConflict) and e.value.status == 409
    assert "UID:e2" in client.get_item(coll, "e2.ics")


def test_dav_put_over_the_size_limit_is_not_a_conflict(small_item_radicale_server):
    # Radicale answers this with 412 too, but reloading the page would not help.
    client, coll = _one_event(_app_for(small_item_radicale_server))
    _, etag = client.get_item_with_etag(coll, "e1.ics")
    big = EVENT.replace("Dentist", "x" * 6000)
    for item, ics, sent in (("e1.ics", big, etag),
                            ("e2.ics", big.replace("UID:e1", "UID:e2"), None)):
        with pytest.raises(DavError) as e:
            client.put_item(coll, item, ics, sent)
        assert not isinstance(e.value, DavConflict) and e.value.status == 412
    assert "SUMMARY:Dentist" in client.get_item(coll, "e1.ics")
    with pytest.raises(DavNotFound):
        client.get_item(coll, "e2.ics")


def test_dav_writes_after_the_calendar_was_deleted(app):
    client, coll = _one_event(app)
    _, etag = client.get_item_with_etag(coll, "e1.ics")
    client.delete_collection(coll)
    with pytest.raises(DavConflict):
        client.put_item(coll, "e1.ics", EVENT, etag)
    with pytest.raises(DavConflict):
        client.delete_item(coll, "e1.ics", etag)
    # A create replaces no version, so it is an ordinary failure.
    with pytest.raises(DavError) as e:
        client.put_item(coll, "e1.ics", EVENT)
    assert not isinstance(e.value, DavConflict) and e.value.status == 409
    assert client.get_collection(coll.id) is None


def test_conflict_shows_409_page(app, monkeypatch, caplog):
    def changed(self):
        raise DavConflict("PUT /alice/a/e1.ics failed: HTTP 412", status=412)
    monkeypatch.setattr(DavClient, "list_collections", changed)
    r = signed_in(app).get("/tasks")
    assert r.status_code == 409
    page = r.get_data(as_text=True)
    assert "Changed on another device" in page
    assert ("This item was changed or deleted on another device, so nothing was saved. "
            "Go back, reload the page and try again.") in page
    assert [x.getMessage() for x in caplog.records if "write conflict" in x.getMessage()] == [
        "calendar write conflict: PUT /alice/a/e1.ics failed: HTTP 412"]


def test_cannot_touch_other_users_collections(app):
    bob = signed_in(app, "bob")
    make_calendar(bob, "Bob's")
    bob_cal = dav_for(app, "bob").list_collections()[0]
    alice = signed_in(app, "alice")
    assert alice.get(f"/settings/collections/{bob_cal.id}").status_code == 404
    alice.post(f"/settings/collections/{bob_cal.id}/delete",
               data={"csrf": "tok", "confirm_name": "Bob's"})
    assert dav_for(app, "bob").get_collection(bob_cal.id) is not None


@pytest.fixture
def open_app(open_radicale_server):
    """The web app on a Radicale whose rights let every user touch everything."""
    return _app_for(open_radicale_server)


def _snapshot(app, user):
    """Everything the user's collections hold, read back from Radicale."""
    client = dav_for(app, user)
    return [(c.id, c.name, c.color, c.events, c.tasks, c.contacts,
             sorted(client.events(c, datetime(2000, 1, 1), datetime(2100, 1, 1))
                    if c.events else client.todos(c) if c.tasks
                    else [client.get_item(c, "c1.vcf")]))
            for c in client.list_collections()]


def test_web_app_keeps_users_apart_when_radicale_allows_everything(open_app, monkeypatch):
    app = open_app
    freeze_today(monkeypatch)  # for /search, which looks from today
    bob = signed_in(app, "bob")
    make_calendar(bob, "Bob's secret cal")
    make_calendar(bob, "Bob's secret list", "tasks")
    make_calendar(bob, "Bob's secret contacts", "addressbook")
    bobs = dav_for(app, "bob")
    cal = next(c for c in bobs.list_collections() if c.events)
    lst = next(c for c in bobs.list_collections() if c.tasks)
    book = next(c for c in bobs.list_collections() if c.contacts)
    bobs.put_item(cal, "e1.ics", EVENT.replace("Dentist", "Bobs-private-event"))
    bobs.put_item(lst, "t1.ics", TODO.replace("Buy milk", "Bobs-private-task"))
    bobs._request("PUT", book.href + "c1.vcf",
                  b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:c1\r\nFN:Bobs-private-contact\r\n"
                  b"N:Contact;Bobs;;;\r\nEND:VCARD\r\n",
                  ok=(201, 204), content_type="text/vcard; charset=utf-8")
    before = _snapshot(app, "bob")

    alice = signed_in(app, "alice")
    make_calendar(alice, "Mine")
    mine = dav_for(app, "alice").list_collections()[0]
    dav_for(app, "alice").put_item(mine, "own.ics", EVENT)

    # The premise: this Radicale would hand bob's data to alice if asked.
    leak = requests.request("PROPFIND", app.radicale["url"] + cal.href, headers={"Depth": "0"},
                            auth=("alice", service.service_password(app.radicale["secret"],
                                                                    "alice")))
    assert leak.status_code == 207

    def pages_hide_bobs_data():
        for url in ("/calendar?month=2026-11", "/agenda?start=2026-11-20", "/tasks",
                    "/settings", "/collections.css", "/search?q=Main+St",
                    "/search?q=private"):
            r = alice.get(url)
            assert r.status_code == 200, url
            for secret in (b"Bob", b"Bobs-private", cal.id.encode(), lst.id.encode(),
                           book.id.encode(), b"bob"):
                assert secret not in r.data, (url, secret)
        # Bob's event has this location too: the search finds alice's only.
        assert b"Dentist" in alice.get("/search?q=Main+St").data

    pages_hide_bobs_data()

    ids = [cal.id, lst.id, book.id,
           f"../bob/{cal.id}", f"bob/{cal.id}", f"../../bob/{cal.id}",
           f"%2e%2e%2fbob%2f{cal.id}", f"..%2fbob%2f{cal.id}", f"/bob/{cal.id}/",
           f"{mine.id}/../../bob/{cal.id}", f"{mine.id}/../../bob/{cal.id}%2f"]
    for cid in ids:
        # Read routes and state-changing routes that take a collection id.
        for item in ("e1.ics", "t1.ics", "../bob/" + cal.id + "/e1.ics", "..", ""):
            r = alice.get("/event", query_string={"c": cid, "i": item})
            assert r.status_code == 404, (cid, item)
        # Ids with a "/" (also %2F, which Werkzeug decodes) get their 404 from
        # routing on the /settings routes, before collection_or_404 runs; only the
        # plain ids test that check. /event takes the id from the query string, so
        # every id reaches get_collection() there.
        quoted = cid.replace("/", "%2F")
        for path in (f"/settings/collections/{quoted}", f"/settings/collections/{cid}",
                     f"/settings/collections/{quoted}/delete",
                     f"/settings/collections/{cid}/delete"):
            assert alice.get(path).status_code == 404, path
            for form in ({"name": "Hacked", "color": "#00ff00"},
                         {"confirm_name": "Bob's secret cal"},
                         {"confirm_name": "Bob's secret list"},
                         {"confirm_name": "Bob's secret contacts"}, {"confirm_name": ""}):
                r = alice.post(path, data={"csrf": "tok", **form})
                assert r.status_code == 404, (path, form)
        for path in (f"/settings/collections/{quoted}/export",
                     f"/settings/collections/{cid}/export"):
            r = alice.get(path)
            assert r.status_code == 404, path
            assert b"Bobs-private" not in r.data, path
        assert _snapshot(app, "bob") == before, cid

    # Alice's own collection with item names that climb into bob's.
    for item in ("../bob/" + cal.id + "/e1.ics", f"../../bob/{cal.id}/e1.ics",
                 f"..%2Fbob%2F{cal.id}%2Fe1.ics", f"%2e%2e/bob/{cal.id}/e1.ics",
                 "../" + cal.id + "/e1.ics", "/bob/" + cal.id + "/e1.ics", "."):
        # Raw URL: %2F reaches the app as "/", where the item name is refused.
        r = alice.get(f"/event?c={mine.id}&i={item}")
        assert r.status_code == 404, item
    # These pass the app's item-name check, so they reach Radicale, which has no item
    # at that path and answers 404, so the app shows its 404 page. None of bob's data
    # comes back and, below, it is unchanged.
    for item in (f"..%5Cbob%5C{cal.id}%5Ce1.ics",  # backslashes
                 f"..%252Fbob%252F{cal.id}%252Fe1.ics"):
        r = alice.get(f"/event?c={mine.id}&i={item}")
        assert r.status_code == 404, item
        assert b"Bobs-private" not in r.data, item
    # Her own event is still served, so the 404s above are not just a broken route.
    assert alice.get("/event", query_string={"c": mine.id, "i": "own.ics"}).status_code == 200
    r = alice.get(f"/settings/collections/{mine.id}/export")
    assert r.status_code == 200 and b"Dentist" in r.data and b"Bobs-private" not in r.data

    assert _snapshot(app, "bob") == before
    pages_hide_bobs_data()
    # Her own collections are untouched by all of this too.
    assert [c.name for c in dav_for(app, "alice").list_collections()] == ["Mine"]
    assert bob.get("/settings").status_code == 200


# One value for every field that reaches a page from Radicale, the identity provider or a
# form. The tests look for its escaped form, so a template that stops escaping fails them.
EVIL = "<x-evil>\"'&</style>"
EVIL_HTML = b"&lt;x-evil&gt;&#34;&#39;&amp;&lt;/style&gt;"


def assert_escaped(body, times=1):
    assert body.count(EVIL_HTML) >= times, body
    assert b"<x-evil" not in body and b"</style>" not in body
    assert b"\"'&" not in body


def event_href(month_page):
    href = re.search(rb'href="(/event\?[^"]+)"', month_page).group(1)
    return href.decode().replace("&amp;", "&")


def test_collection_name_is_escaped_on_every_page_that_shows_it(app):
    c = signed_in(app)
    make_calendar(c, "<script>alert(1)</script>")
    body = c.get("/settings").data
    assert b"<script>alert" not in body and b"&lt;script&gt;" in body

    # The name goes through Radicale and comes back; every page that shows it escapes it.
    for user, kind, pages in (
            ("bob", "calendar", ("/calendar?month=2026-11", "/agenda?start=2026-11-20")),
            ("carol", "tasks", ("/tasks",))):
        c = signed_in(app, user)
        r = c.post("/settings/collections", data={"csrf": "tok", "kind": kind, "name": EVIL,
                                                  "color": "#ff0000"}, follow_redirects=True)
        assert_escaped(r.data, 2)  # the "Created" flash and the list in Settings
        coll = dav_for(app, user).list_collections()[0]
        assert coll.name == EVIL
        for page in ("/settings", f"/settings/collections/{coll.id}",
                     f"/settings/collections/{coll.id}/delete", *pages):
            r = c.get(page)
            assert r.status_code == 200, page
            assert_escaped(r.data)
        r = c.post(f"/settings/collections/{coll.id}", data={"csrf": "tok", "name": EVIL + "2",
                                                              "color": "#00ff00"},
                   follow_redirects=True)
        assert_escaped(r.data, 2)
        r = c.post(f"/settings/collections/{coll.id}/delete",
                   data={"csrf": "tok", "confirm_name": EVIL + "2"}, follow_redirects=True)
        assert r.status_code == 200 and dav_for(app, user).list_collections() == []
        assert_escaped(r.data)


def test_collection_name_is_escaped_in_the_event_page(app, monkeypatch):
    freeze_today(monkeypatch)
    c = signed_in(app)
    make_calendar(c, EVIL)
    client = dav_for(app)
    client.put_item(client.list_collections()[0], "e1.ics", EVENT)
    assert_escaped(c.get(event_href(c.get("/calendar?month=2026-11").data)).data)
    assert_escaped(c.get("/search?q=dentist").data)


def test_event_fields_from_radicale_are_escaped_on_every_page(app, monkeypatch):
    freeze_today(monkeypatch)
    c = signed_in(app)
    make_calendar(c, "Home")
    client = dav_for(app)
    cal = client.list_collections()[0]
    ics = (EVENT.replace("SUMMARY:Dentist <b>", "SUMMARY:" + EVIL)
           .replace("LOCATION:Main St", "LOCATION:" + EVIL)
           .replace("DESCRIPTION:Bring card", "DESCRIPTION:" + EVIL)
           .replace("END:VEVENT", "URL:http://example.com/" + EVIL + "\r\nEND:VEVENT"))
    client.put_item(cal, "e1.ics", ics)

    month = c.get("/calendar?month=2026-11").data
    assert_escaped(month, 2)  # the chip's title attribute and its text
    assert_escaped(c.get("/agenda?start=2026-11-20").data, 2)  # summary and location
    assert_escaped(c.get("/search?q=x-evil").data, 2)  # summary and location
    detail = c.get(event_href(month)).data
    assert_escaped(detail, 5)  # title, heading, location, link and description
    assert b"http://example.com/" + EVIL_HTML in detail


def test_event_url_with_a_script_scheme_is_text_not_a_link(app):
    c = signed_in(app)
    make_calendar(c, "Home")
    client = dav_for(app)
    ics = EVENT.replace("END:VEVENT", "URL:javascript:alert(1)\r\nEND:VEVENT")
    client.put_item(client.list_collections()[0], "e1.ics", ics)
    detail = c.get(event_href(c.get("/calendar?month=2026-11").data)).data
    assert b"javascript:alert(1)" in detail
    assert b"href=\"javascript" not in detail and b"href='javascript" not in detail


def test_task_fields_from_radicale_are_escaped(app):
    c = signed_in(app)
    make_calendar(c, "Chores", "tasks")
    client = dav_for(app)
    lst = client.list_collections()[0]
    client.put_item(lst, "t1.ics", TODO.replace("Buy milk", EVIL).replace(
        "END:VTODO", "DESCRIPTION:" + EVIL + "\r\nEND:VTODO"))
    done = TODO.replace("UID:t1", "UID:t2").replace("Buy milk", EVIL)
    # The item's name is the other client's choice too, and goes into the form.
    client.put_item(lst, "t2 &lt;#%.ics",
                    done.replace("END:VTODO", "STATUS:COMPLETED\r\nEND:VTODO"))
    page = c.get("/tasks").data
    # Open summary, note and button label; completed summary and button label.
    assert_escaped(page, 5)
    assert b'aria-label="Complete ' + EVIL_HTML + b'"' in page
    assert b'aria-label="Reopen ' + EVIL_HTML + b'"' in page
    assert b'name="i" value="t2 &amp;lt;#%.ics"' in page
    # Those characters reach the item they name.
    fields = next(f for a, f, _ in task_forms(c) if a == "/tasks/reopen")
    assert c.post("/tasks/reopen", data=fields).status_code == 302
    assert "NEEDS-ACTION" in client.get_item(lst, "t2 &lt;#%.ics")


def test_app_password_label_is_escaped(app):
    c = signed_in(app)
    r = c.post("/settings/app-passwords", data={"label": EVIL, "csrf": "tok"})
    assert r.status_code == 200
    assert_escaped(r.data)
    assert_escaped(c.get("/settings").data)


def test_site_name_is_escaped(app):
    app.config["SITE_NAME"] = EVIL
    assert_escaped(app.test_client().get("/").data, 2)  # title and brand


def put_raw_color(app, coll, color):
    root = ET.Element("{DAV:}propertyupdate")
    prop = ET.SubElement(ET.SubElement(root, "{DAV:}set"), "{DAV:}prop")
    ET.SubElement(prop, "{http://apple.com/ns/ical/}calendar-color").text = color
    dav_for(app)._request("PROPPATCH", coll.href, ET.tostring(root))


HOSTILE_COLORS = [
    "red;} body{display:none} x{",
    "#fff</style>",
    "url(javascript:alert(1))",
    "expression(alert(1))",
    "#ff0000;}body{display:none}",
    "#ff0000 ; background:url(//192.0.2.1/x)",
    "#ggg000",
    "#ff0000\n}body{display:none}",
]


def test_collections_css_only_ever_holds_cleaned_colors(app):
    c = signed_in(app)
    colors = {"v0": ("#AABBCC", "#aabbcc"), "v1": ("#11223344", "#112233")}
    colors.update({f"h{i}": (h, "#2f5bd3") for i, h in enumerate(HOSTILE_COLORS)})
    for name in colors:
        make_calendar(c, name)
    expected = []
    for coll in dav_for(app).list_collections():
        raw, cleaned = colors[coll.name]
        put_raw_color(app, coll, raw)  # Radicale keeps what it is sent
        expected.append(f".{coll.css}{{--cal:{cleaned}}}")
    assert len(expected) == len(colors)

    r = c.get("/collections.css")
    assert r.status_code == 200 and r.mimetype == "text/css"
    assert sorted(r.get_data(as_text=True).splitlines()) == sorted(expected)
    for frag in (*HOSTILE_COLORS, "display", "javascript", "expression", "url(", "</style",
                 "192.0.2.1"):
        assert frag.encode() not in r.data


def test_collections_css_requires_sign_in_and_only_lists_own_collections(app):
    make_calendar(signed_in(app, "bob"), "Bob's", color="#00ff00")
    make_calendar(signed_in(app, "alice"), "Mine", color="#0000ff")
    bob_cal = dav_for(app, "bob").list_collections()[0]
    alice_cal = dav_for(app, "alice").list_collections()[0]
    assert app.test_client().get("/collections.css").status_code == 302
    r = signed_in(app, "alice").get("/collections.css")
    assert r.status_code == 200
    assert r.get_data(as_text=True) == f".{alice_cal.css}{{--cal:#0000ff}}\n"
    assert bob_cal.css.encode() not in r.data


# -- calendar views -------------------------------------------------------------

EVENT = """BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:test\r\nBEGIN:VEVENT\r\nUID:e1\r\nDTSTAMP:20260101T000000Z\r
SUMMARY:Dentist <b>\r\nLOCATION:Main St\r\nDESCRIPTION:Bring card\r
DTSTART;TZID=America/New_York:20261127T150000\r\nDTEND;TZID=America/New_York:20261127T160000\r
END:VEVENT\r\nEND:VCALENDAR\r\n"""

TODO = """BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:test\r\nBEGIN:VTODO\r\nUID:t1\r\nDTSTAMP:20260101T000000Z\r
SUMMARY:Buy milk\r\nDUE;VALUE=DATE:20991231\r\nEND:VTODO\r\nEND:VCALENDAR\r\n"""


def test_month_agenda_and_event_views(app):
    c = signed_in(app)
    make_calendar(c, "Home")
    client = dav_for(app)
    cal = client.list_collections()[0]
    client.put_item(cal, "e1.ics", EVENT)

    month = c.get("/calendar?month=2026-11").data
    assert b"Dentist &lt;b&gt;" in month and b"3pm" in month
    assert b"November 2026" in month

    agenda = c.get("/agenda?start=2026-11-20").data
    assert b"Dentist" in agenda and b"Main St" in agenda

    href = re.search(rb'href="(/event\?[^"]+)"', month).group(1).decode().replace("&amp;", "&")
    detail = c.get(href)
    assert detail.status_code == 200
    assert b"Bring card" in detail.data and b"3pm" in detail.data and b"4pm" in detail.data

    css = c.get("/collections.css")
    assert css.mimetype == "text/css" and f".{cal.css}{{--cal:#ff0000}}".encode() in css.data


def two_calendars(app):
    """alice signed in, with an event in each of her calendars Home and Work."""
    c = signed_in(app)
    make_calendar(c, "Home")
    make_calendar(c, "Work")
    client = dav_for(app)
    home, work = client.list_collections()
    client.put_item(home, "e1.ics", EVENT)
    client.put_item(work, "e2.ics", EVENT.replace("UID:e1", "UID:e2").replace("Dentist", "Standup"))
    return c, home, work


_LEGEND_BOX = (r'<input type="checkbox" name="show" value="([^"]*)"( checked)?>'
               r'<span class="dot [^"]*"></span>([^<]*)</label>')


def legend(client, url):
    """{calendar name: whether its box is checked} in the legend of a month or agenda page."""
    page = client.get(url).get_data(as_text=True)
    return {html.unescape(name): bool(checked)
            for _, checked, name in re.findall(_LEGEND_BOX, page)}


def update_legend(client, url, *show):
    """Send the legend's form on url as a browser would, with the named calendars checked."""
    page = client.get(url).get_data(as_text=True)
    action, form = re.search(r'<form method="post" action="(/calendar/visibility)">(.*?)</form>',
                             page, re.S).groups()
    data = {}
    for name, value in re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', form):
        data.setdefault(name, []).append(html.unescape(value))
    data["show"] = [html.unescape(value) for value, _, name in re.findall(_LEGEND_BOX, form)
                    if html.unescape(name) in show]
    return client.post(action, data=data)


def test_hidden_calendar_leaves_month_and_agenda_until_shown_again(app):
    c, _, _ = two_calendars(app)
    month, agenda = "/calendar?month=2026-11", "/agenda?start=2026-11-20"
    assert legend(c, month) == legend(c, agenda) == {"Home": True, "Work": True}
    empty = "/agenda?start=2027-06-01"  # 60 days without any event
    all_of_them = "Nothing scheduled in these 60 days."
    shown_only = "Nothing scheduled in these 60 days in the calendars shown."
    assert all_of_them in c.get(empty).get_data(as_text=True)

    r = update_legend(c, month, "Work")
    assert r.status_code == 302 and r.headers["Location"] == month
    for url in (month, agenda):
        page = c.get(url).get_data(as_text=True)
        assert "Standup" in page and "Dentist" not in page
        assert legend(c, url) == {"Home": False, "Work": True}
    assert shown_only in c.get(empty).get_data(as_text=True)

    # With nothing checked, both stay in the legend to be turned back on.
    r = update_legend(c, agenda)
    assert r.status_code == 302 and r.headers["Location"] == agenda
    for url in (month, agenda):
        page = c.get(url).get_data(as_text=True)
        assert "Standup" not in page and "Dentist" not in page
        assert legend(c, url) == {"Home": False, "Work": False}
    assert shown_only in c.get(agenda).get_data(as_text=True)

    assert update_legend(c, agenda, "Home", "Work").status_code == 302
    for url in (month, agenda):
        page = c.get(url).get_data(as_text=True)
        assert "Standup" in page and "Dentist" in page
        assert legend(c, url) == {"Home": True, "Work": True}
    assert all_of_them in c.get(empty).get_data(as_text=True)
    # A hidden calendar that has since been deleted doesn't count.
    app.test_store.set_hidden_calendars("alice", {"deleted-since"})
    assert all_of_them in c.get(empty).get_data(as_text=True)


def test_hidden_calendar_is_not_fetched(app, monkeypatch):
    c, _, work = two_calendars(app)
    assert update_legend(c, "/calendar?month=2026-11", "Work").status_code == 302
    fetched = []
    events = DavClient.events

    def spy(self, coll, start, end):
        fetched.append(coll.id)
        return events(self, coll, start, end)

    monkeypatch.setattr(DavClient, "events", spy)
    assert c.get("/calendar?month=2026-11").status_code == 200
    assert c.get("/agenda?start=2026-11-20").status_code == 200
    assert fetched == [work.id, work.id]


def test_only_listed_calendars_the_user_has_are_stored_as_hidden(app):
    c, home, _ = two_calendars(app)
    make_calendar(c, "Chores", "tasks")
    chores = next(x for x in dav_for(app).list_collections() if x.tasks)
    make_calendar(signed_in(app, "bob"), "Bob's")
    bobs = dav_for(app, "bob").list_collections()[0]
    month = "/calendar?month=2026-11"
    app.test_store.set_hidden_calendars("alice", {"deleted-since"})
    assert legend(c, month) == {"Home": True, "Work": True}

    # Work isn't listed, as if it had been created after the page was loaded.
    r = c.post("/calendar/visibility", data={
        "csrf": "tok", "from": "month", "at": "2026-11",
        "listed": [home.id, chores.id, bobs.id, "no-such-id", "../bob"]})
    assert r.status_code == 302
    assert app.test_store.hidden_calendars("alice") == {home.id}
    assert app.test_store.hidden_calendars("bob") == set()
    assert legend(c, month) == {"Home": False, "Work": True}


def test_hidden_calendar_the_form_did_not_list_stays_hidden(app):
    # As if Work had been created and hidden elsewhere after this page was loaded.
    c, home, work = two_calendars(app)
    app.test_store.set_hidden_calendars("alice", {work.id})
    r = c.post("/calendar/visibility", data={
        "csrf": "tok", "from": "month", "at": "2026-11",
        "listed": home.id, "show": home.id})
    assert r.status_code == 302
    assert app.test_store.hidden_calendars("alice") == {work.id}
    assert legend(c, "/calendar?month=2026-11") == {"Home": True, "Work": False}


def test_hidden_calendars_are_per_user_even_with_the_same_id(app):
    # A device picks its calendar's id, so two users can have the same one. This one
    # holds an entity, which only comes back unchanged if the form escapes it.
    for user in ("alice", "bob"):
        client = dav_for(app, user)
        client._request("MKCALENDAR", client.home + "team%20%26amp%3B%20co/", ok=(201,))
        coll = client.list_collections()[0]
        client.update_collection(coll, "Team", None)
        client.put_item(coll, "e1.ics", EVENT)
    alice, bob = signed_in(app), signed_in(app, "bob")
    month = "/calendar?month=2026-11"
    page = alice.get(month).data
    for field in (b"listed", b"show"):
        assert b'name="' + field + b'" value="team &amp;amp; co"' in page

    assert update_legend(alice, month).status_code == 302
    assert app.test_store.hidden_calendars("alice") == {"team &amp; co"}
    assert app.test_store.hidden_calendars("bob") == set()
    assert b"Dentist" not in alice.get(month).data
    assert b"Dentist" in bob.get(month).data
    assert legend(bob, month) == {"Team": True}

    assert update_legend(bob, month, "Team").status_code == 302
    assert app.test_store.hidden_calendars("bob") == set()
    assert app.test_store.hidden_calendars("alice") == {"team &amp; co"}
    assert legend(alice, month) == {"Team": False}


@pytest.mark.parametrize("form, location", [
    ({"from": "month", "at": "2027-02"}, "/calendar?month=2027-02"),
    ({"from": "agenda", "at": "2026-10-20"}, "/agenda?start=2026-10-20"),
    ({}, "/calendar?month=2026-11"),
    ({"from": "https://example.com/", "at": "2027-02"}, "/calendar?month=2026-11"),
    ({"from": "month", "at": "//example.com"}, "/calendar?month=2026-11"),
    ({"from": "agenda", "at": "https://example.com/"}, "/calendar?month=2026-11"),
])
def test_visibility_form_returns_to_its_view(app, monkeypatch, form, location):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 15, 12, tzinfo=tz)

    monkeypatch.setattr(web, "datetime", Clock)
    monkeypatch.setattr(web, "time_now", lambda: int(time.time()))  # for the session's age
    r = signed_in(app).post("/calendar/visibility", data={"csrf": "tok", **form})
    assert r.status_code == 302 and r.headers["Location"] == location


def freeze_today(monkeypatch):
    """The app's clock reads noon on 2026-11-15; sessions keep the real time."""
    class Meta(type):
        def __instancecheck__(cls, value):  # for the app's own isinstance() checks
            return isinstance(value, datetime)

    class Clock(datetime, metaclass=Meta):
        combine = datetime.combine

        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 15, 12, tzinfo=tz)

    monkeypatch.setattr(web, "datetime", Clock)
    monkeypatch.setattr(web, "time_now", lambda: int(time.time()))


def all_day(uid, day, extra=""):
    return (f"BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:20260101T000000Z\r\nSUMMARY:{uid}\r\n"
            f"DTSTART;VALUE=DATE:{day}\r\n{extra}END:VEVENT\r\n")


def results(client, q):
    """(date, time, title) of each row on the search page for q."""
    r = client.get("/search", query_string={"q": q})
    assert r.status_code == 200
    rows = re.findall(r'<span class="date">([^<]*)</span>\s*<span class="time">([^<]*)</span>\s*'
                      r'<span class="what">([^<]*)', r.get_data(as_text=True))
    return [tuple(html.unescape(v).strip() for v in row) for row in rows]


def test_search_finds_events_in_every_calendar_and_states_the_range(app, monkeypatch):
    freeze_today(monkeypatch)
    c, _, work = two_calendars(app)
    assert b'<a href="/search" >Search</a>' in c.get("/tasks").data
    assert update_legend(c, "/calendar?month=2026-11", "Home").status_code == 302  # hides Work
    assert app.test_store.hidden_calendars("alice") == {work.id}

    page = c.get("/search?q=+MAIN+st+").get_data(as_text=True)
    assert ("Searching events from Sat, Nov 15, 2025 to Tue, Nov 14, 2028 in all your calendars."
            in page)
    assert 'name="q" value="MAIN st" maxlength="100"' in page
    assert '<a href="/search" aria-current="page">Search</a>' in page
    assert results(c, "main st") == [("Fri, Nov 27, 2026", "3pm", "Dentist <b>"),
                                     ("Fri, Nov 27, 2026", "3pm", "Standup <b>")]
    assert "\u00b7 Home</span>" in page and "\u00b7 Work</span>" in page
    assert results(c, "standup") == [("Fri, Nov 27, 2026", "3pm", "Standup <b>")]

    # A row opens its event, whose link back goes to the event's month.
    href = event_href(c.get("/search?q=standup").data)
    assert back_link(c, href) == (b"/calendar?month=2026-11", b"Back to calendar")


def test_search_looks_from_one_year_back_to_two_years_ahead(app, monkeypatch):
    freeze_today(monkeypatch)
    c = signed_in(app)
    assert import_file(c, ics_file(
        all_day("edge-before", "20251114"), all_day("edge-first", "20251115"),
        all_day("edge-last", "20281114"), all_day("edge-after", "20281115"),
        # In New York, 23:00 on the last day and 00:00 on the day after it.
        vevent("edge-late").replace("DTSTART:20260301T100000Z", "DTSTART:20281115T040000Z"),
        vevent("edge-next").replace("DTSTART:20260301T100000Z", "DTSTART:20281115T050000Z"),
    )).status_code == 302
    assert [title for _, _, title in results(c, "edge")] == [
        "edge-first", "edge-last", "Event edge-late"]


def test_search_shows_a_recurring_event_once_at_its_next_occurrence(app, monkeypatch):
    freeze_today(monkeypatch)
    c = signed_in(app)
    assert import_file(c, ics_file(
        all_day("gym weekly", "20261102", "RRULE:FREQ=WEEKLY\r\n"),
        all_day("gym ended", "20261001", "RRULE:FREQ=WEEKLY;COUNT=3\r\n"),
        all_day("gym once", "20261201"),
    )).status_code == 302
    assert results(c, "gym") == [("Thu, Oct 15, 2026", "All day", "gym ended"),
                                 ("Mon, Nov 16, 2026", "All day", "gym weekly"),
                                 ("Tue, Dec 1, 2026", "All day", "gym once")]
    page = c.get("/search?q=gym").get_data(as_text=True)
    assert page.count('<span class="badge">Repeats</span>') == 2


def test_search_says_when_there_are_more_results_than_it_shows(app, monkeypatch):
    freeze_today(monkeypatch)
    c = signed_in(app)
    assert import_file(c, ics_file(*(all_day(f"party {n}", "20261201")
                                     for n in range(200)))).status_code == 302
    assert len(results(c, "party")) == 200
    assert b"matching events" not in c.get("/search?q=party").data

    client = dav_for(app)
    client.put_item(client.list_collections()[0], "old.ics",
                    ics_file(all_day("party old", "20260101")))
    rows = results(c, "party")
    # The past one is left out, though it starts before all the others.
    assert len(rows) == 200 and {day for day, _, _ in rows} == {"Tue, Dec 1, 2026"}
    assert (b"Showing 200 of 201 matching events, upcoming ones first."
            in c.get("/search?q=party").data)


def test_search_text_is_escaped(app, monkeypatch):
    freeze_today(monkeypatch)
    c = signed_in(app)
    make_calendar(c, "Home")
    page = c.get("/search", query_string={"q": "<script>alert(1)</script>"}).get_data(as_text=True)
    assert "<script" not in page
    escaped = "&lt;script&gt;alert(1)&lt;/script&gt;"
    assert f'value="{escaped}"' in page
    assert f"No events match \u201c{escaped}\u201d." in page
    assert_escaped(c.get("/search", query_string={"q": EVIL}).data, 2)


def test_search_text_is_cut_to_100_characters(app, monkeypatch):
    freeze_today(monkeypatch)
    c = signed_in(app)
    assert import_file(c, ics_file(all_day("a" * 100, "20261201"))).status_code == 302
    long = "a" * 100 + "zzz"
    assert len(results(c, long)) == 1
    page = c.get("/search", query_string={"q": long}).get_data(as_text=True)
    assert f'value="{"a" * 100}"' in page and "zzz" not in page


@pytest.mark.parametrize("url", ["/search", "/search?q=", "/search?q=+++"])
def test_search_without_text_shows_only_the_form(app, monkeypatch, url):
    c = signed_in(app)
    make_calendar(c, "Home")
    client = dav_for(app)
    client.put_item(client.list_collections()[0], "e1.ics", EVENT)
    methods = []
    request = DavClient._request

    def watched(self, method, *args, **kwargs):
        methods.append(method)
        return request(self, method, *args, **kwargs)

    monkeypatch.setattr(DavClient, "_request", watched)
    page = c.get(url).get_data(as_text=True)
    assert 'type="search" name="q" value=""' in page
    assert "Dentist" not in page and "No events match" not in page
    assert "REPORT" not in methods


def test_search_says_when_an_item_could_not_be_searched(app, monkeypatch):
    freeze_today(monkeypatch)
    c = signed_in(app)
    make_calendar(c, "Home")
    client = dav_for(app)
    cal = client.list_collections()[0]
    client.put_item(cal, "e1.ics", EVENT)
    assert b"couldn't be shown" not in c.get("/search?q=dentist").data
    client.put_item(cal, "burst.ics", EVENT.replace("UID:e1", "UID:burst").replace(
        "END:VEVENT", "RRULE:FREQ=MINUTELY\r\nEND:VEVENT"))
    page = c.get("/search?q=dentist").get_data(as_text=True)
    assert "1 item couldn't be shown." in page
    assert results(c, "dentist") == [("Fri, Nov 27, 2026", "3pm", "Dentist <b>")]


def test_search_finds_a_twice_daily_event(app, monkeypatch):
    freeze_today(monkeypatch)
    c = signed_in(app)
    # About 2,190 occurrences in the search range: more than a page allows.
    pills = vevent("pills", "RRULE:FREQ=DAILY;BYHOUR=8,20\r\n").replace("20260301", "20250101")
    assert import_file(c, ics_file(pills)).status_code == 302
    assert [title for _, _, title in results(c, "pills")] == ["Event pills"]
    assert b"couldn't be shown" not in c.get("/search?q=pills").data


def test_search_stops_at_the_page_deadline_and_says_so(app, monkeypatch):
    freeze_today(monkeypatch)
    c = signed_in(app)
    make_calendar(c, "Home")
    client = dav_for(app)
    client.put_item(client.list_collections()[0], "e1.ics", EVENT)
    assert len(results(c, "dentist")) == 1
    # A second in the past: Windows clocks before Python 3.13 tick every 15 ms.
    monkeypatch.setattr(calview, "page_deadline", lambda: time.monotonic() - 1)
    assert results(c, "dentist") == []
    page = c.get("/search?q=dentist").get_data(as_text=True)
    assert "1 item couldn't be shown." in page
    assert "No match for \u201cdentist\u201d in the events that could be searched." in page
    assert "No events match" not in page


def test_search_text_is_not_logged(app, monkeypatch, caplog):
    freeze_today(monkeypatch)
    c = signed_in(app)
    make_calendar(c, "Home")
    client = dav_for(app)
    cal = client.list_collections()[0]
    term = "zq-private-term"
    client.put_item(cal, "e1.ics", EVENT.replace("Main St", term))
    client.put_item(cal, "burst.ics", EVENT.replace("UID:e1", "UID:burst").replace(
        "Main St", term).replace("END:VEVENT", "RRULE:FREQ=MINUTELY\r\nEND:VEVENT"))
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger=app.logger.name)  # the app sets its own

    caplog.clear()
    assert len(results(c, term)) == 1
    assert "skipping item burst.ics" in caplog.text
    assert term not in caplog.text.lower()

    def fail(*args):
        raise DavError("no answer")

    monkeypatch.setattr(DavClient, "events", fail)
    caplog.clear()
    assert c.get("/search", query_string={"q": term}).status_code == 502
    assert "calendar server error" in caplog.text
    assert term not in caplog.text.lower()


@pytest.mark.parametrize("month", ["2026-05\n", "\uff12\uff10\uff12\uff16-\uff10\uff15"])
def test_calendar_month_param_must_match_exactly(app, month):
    c = signed_in(app)
    expected = c.get("/calendar?month=garbage").data
    resp = c.get("/calendar", query_string={"month": month})
    assert resp.status_code == 200
    assert re.search(rb"<h1>([^<]*)</h1>", resp.data).group(1) == \
        re.search(rb"<h1>([^<]*)</h1>", expected).group(1)


@pytest.mark.parametrize("start", ["9999-12-01", "0001-01-01", "1899-12-31", "2201-01-01"])
def test_agenda_start_outside_supported_years_shows_today(app, start):
    c = signed_in(app)
    r = c.get(f"/agenda?start={start}")
    assert r.status_code == 200
    today = datetime.now(ZoneInfo(BASE_CFG["DEFAULT_TIMEZONE"])).date()
    days = (today, today - timedelta(days=1))  # in case midnight passed
    starts = {(d - timedelta(days=60)).isoformat() for d in days}
    assert any(f"start={s}".encode() in r.data for s in starts)


@pytest.mark.parametrize("start", [
    "20261120", "2026-W47-5", "2026-11-20%0a", "%0a2026-11-20", "٢٠٢٦-11-20",
    "2026-11-20T00:00:00", "2026-1-20", ""])
def test_agenda_start_accepts_only_yyyy_mm_dd(app, start):
    c = signed_in(app)
    r = c.get(f"/agenda?start={start}")
    assert r.status_code == 200
    today = datetime.now(ZoneInfo(BASE_CFG["DEFAULT_TIMEZONE"])).date()
    days = (today, today - timedelta(days=1))  # in case midnight passed
    starts = {(d - timedelta(days=60)).isoformat() for d in days}
    assert any(f"start={s}".encode() in r.data for s in starts)
    assert b"start=2026-09-21" not in r.data  # what 2026-11-20 would give


def test_agenda_start_in_yyyy_mm_dd_is_used(app):
    r = signed_in(app).get("/agenda?start=2026-11-20")
    assert r.status_code == 200 and b"start=2026-09-21" in r.data


@pytest.mark.parametrize("start, prev", [("1900-01-01", "1899-11-02"), ("2200-12-31", "2200-11-01")])
def test_agenda_start_on_first_and_last_supported_day_is_kept(app, start, prev):
    r = signed_in(app).get(f"/agenda?start={start}")
    assert r.status_code == 200 and f"start={prev}".encode() in r.data


def test_event_page_tells_moved_occurrence_from_plain_one_at_the_same_start(app):
    c = signed_in(app)  # the default zone is America/New_York
    make_calendar(c, "Home")
    client = dav_for(app)
    cal = client.list_collections()[0]
    # Weekly from 27 Nov; the 4 Dec occurrence is moved onto 11 Dec 15:00, where
    # the plain third occurrence is too, so the month shows two links with the
    # same start.
    master = EVENT.replace("UID:e1", "UID:m").replace("Dentist <b>", "Standup").replace(
        "DTEND;TZID=America/New_York:20261127T160000",
        "DTEND;TZID=America/New_York:20261127T160000\r\nRRULE:FREQ=WEEKLY;COUNT=3")
    moved = (
        "BEGIN:VEVENT\r\nUID:m\r\nDTSTAMP:20260101T000000Z\r\nSUMMARY:Moved\r\n"
        "LOCATION:Annex\r\nRECURRENCE-ID;TZID=America/New_York:20261204T150000\r\n"
        "DTSTART;TZID=America/New_York:20261211T150000\r\n"
        "DTEND;TZID=America/New_York:20261211T160000\r\nEND:VEVENT\r\n")
    client.put_item(cal, "m.ics", master.replace("END:VCALENDAR", moved + "END:VCALENDAR"))
    month = c.get("/calendar?month=2026-12").data.decode()
    hrefs = [h.replace("&amp;", "&") for h in re.findall(r'href="(/event\?[^"]+)"', month)]
    assert len(hrefs) == 2 and "rid=" in hrefs[0]
    assert len({re.search(r"start=[^&]+", h).group(0) for h in hrefs}) == 1
    pages = [c.get(h).data for h in hrefs]
    assert sorted(b"Annex" in p for p in pages) == [False, True]
    assert sorted(b"Moved" in p for p in pages) == [False, True]
    assert sorted(b"Standup" in p for p in pages) == [False, True]
    assert all(b"Fri, Dec 11, 2026" in p for p in pages)


def test_event_page_ignores_a_rid_the_app_does_not_write(app):
    c = signed_in(app)
    make_calendar(c, "Home")
    client = dav_for(app)
    cal = client.list_collections()[0]
    master = EVENT.replace("UID:e1", "UID:m").replace("Dentist <b>", "Standup").replace(
        "DTEND;TZID=America/New_York:20261127T160000",
        "DTEND;TZID=America/New_York:20261127T160000\r\nRRULE:FREQ=WEEKLY;COUNT=3")
    moved = (
        "BEGIN:VEVENT\r\nUID:m\r\nDTSTAMP:20260101T000000Z\r\nSUMMARY:Moved\r\n"
        "RECURRENCE-ID;TZID=America/New_York:20261204T150000\r\n"
        "DTSTART;TZID=America/New_York:20261211T150000\r\n"
        "DTEND;TZID=America/New_York:20261211T160000\r\nEND:VEVENT\r\n")
    client.put_item(cal, "m.ics", master.replace("END:VCALENDAR", moved + "END:VCALENDAR"))
    query = {"c": cal.id, "i": "m.ics", "start": "2026-12-11T15:00:00-05:00"}
    # A rid the app writes, naming the plain occurrence: it stays itself.
    r = c.get("/event", query_string={**query, "rid": "2026-12-11T15:00:00-05:00"})
    assert b"Standup" in r.data and b"Moved" not in r.data
    # One it doesn't write (read by fromisoformat on 3.11+) is unusable: matched by start.
    for rid in ("20261211T150000-0500", "2026-12-11T20:00:00Z"):
        r = c.get("/event", query_string={**query, "rid": rid})
        assert b"Moved" in r.data and b"Standup" not in r.data, rid


def test_event_page_with_dates_that_cannot_be_shown(app):
    c = signed_in(app)  # the default zone is America/New_York
    make_calendar(c, "Home")
    client = dav_for(app)
    cal = client.list_collections()[0]
    client.put_item(cal, "w.ics", EVENT.replace("UID:e1", "UID:w").replace(
        "DTEND;TZID=America/New_York:20261127T160000",
        "DTEND;TZID=America/New_York:20261127T160000\r\nRRULE:FREQ=WEEKLY"))
    client.put_item(cal, "far.ics", EVENT.replace("UID:e1", "UID:far").replace(
        "DTSTART;TZID=America/New_York:20261127T150000", "DTSTART:00010101T010000Z").replace(
        "DTEND;TZID=America/New_York:20261127T160000", "DTEND:00010101T020000Z"))
    # An occurrence from the link that can't be shown falls back to the event itself.
    r = c.get("/event", query_string={"c": cal.id, "i": "w.ics", "start": "0001-01-01T01:00:00+00:00"})
    assert r.status_code == 200 and b"Bring card" in r.data and b"Fri, Nov 27, 2026" in r.data
    # Forms the app doesn't write (read by fromisoformat on 3.11+ only) fall back too.
    for value in ("20261204T150000", "2026-12-04T15:00:00Z", "2026-W49-5", "20261204",
                  "2026-12-04T15:00:00-05:00\n", "2026-12-04T24:00:00+00:00"):
        r = c.get("/event", query_string={"c": cal.id, "i": "w.ics", "start": value})
        assert r.status_code == 200 and b"Fri, Nov 27, 2026" in r.data, value
    r = c.get("/event", query_string={"c": cal.id, "i": "w.ics", "start": "2026-12-04T15:00:00-05:00"})
    assert r.status_code == 200 and b"Fri, Dec 4, 2026" in r.data
    # An event that can't be shown at all is not found, rather than an error.
    assert c.get("/event", query_string={"c": cal.id, "i": "far.ics"}).status_code == 404


def test_runaway_recurrence_does_not_block_pages(app):
    c = signed_in(app)
    make_calendar(c, "Home")
    client = dav_for(app)
    cal = client.list_collections()[0]
    client.put_item(cal, "e1.ics", EVENT)
    client.put_item(cal, "burst.ics", EVENT.replace("UID:e1", "UID:burst").replace(
        "SUMMARY:Dentist <b>", "SUMMARY:Burst").replace("END:VEVENT", "RRULE:FREQ=SECONDLY\r\nEND:VEVENT"))
    for path in ("/calendar?month=2026-11", "/agenda?start=2026-11-20"):
        started = time.monotonic()
        r = c.get(path)
        assert time.monotonic() - started < 10
        assert r.status_code == 200
        assert b"Dentist" in r.data and b"Burst" not in r.data


def test_page_deadline_is_shared_by_all_calendars(app, monkeypatch):
    c = signed_in(app)
    make_calendar(c, "A")
    make_calendar(c, "B")
    client = dav_for(app)
    for cal in client.list_collections():
        client.put_item(cal, "e1.ics", EVENT.replace("SUMMARY:Dentist <b>", f"SUMMARY:Event{cal.name}"))
    calls = []

    def passed_deadline():
        calls.append(1)
        return time.monotonic() - 1  # Windows clocks before Python 3.13 tick every 15 ms

    with monkeypatch.context() as m:
        m.setattr(calview, "page_deadline", passed_deadline)
        body = c.get("/agenda?start=2026-11-20").data
    assert len(calls) == 1  # one deadline for the whole page...
    assert b"EventA" not in body and b"EventB" not in body  # ...used for every calendar
    body = c.get("/agenda?start=2026-11-20").data
    assert b"EventA" in body and b"EventB" in body


def test_page_deadline_starts_after_fetching(app, monkeypatch):
    c = signed_in(app)
    make_calendar(c, "Home")
    client = dav_for(app)
    client.put_item(client.list_collections()[0], "e1.ics", EVENT)
    slow_events = DavClient.events

    def slow_fetch(self, *args):
        time.sleep(1.5)  # Radicale's time doesn't count against the page
        return slow_events(self, *args)

    monkeypatch.setattr(DavClient, "events", slow_fetch)
    monkeypatch.setattr(calview, "PAGE_SECONDS", 1)
    assert b"Dentist" in c.get("/agenda?start=2026-11-20").data


def test_pages_say_when_items_cannot_be_shown(app, monkeypatch):
    c = signed_in(app)
    assert c.post("/settings/preferences", data={"csrf": "tok", "timezone": "Asia/Tokyo",
                                                 "week_start": "6"}).status_code == 302
    make_calendar(c, "Home")
    make_calendar(c, "Work")
    make_calendar(c, "Chores", "tasks")
    make_calendar(c, "Errands", "tasks")
    client = dav_for(app)
    colls = client.list_collections()
    home, work = [x for x in colls if x.events]
    chores, errands = [x for x in colls if x.tasks]
    client.put_item(home, "e1.ics", EVENT)
    client.put_item(chores, "t1.ics", TODO)
    events = ("/calendar?month=2026-11", "/agenda?start=2026-11-20")

    def page(path):
        r = c.get(path)
        assert r.status_code == 200
        return r.get_data(as_text=True)

    for path in (*events, "/tasks"):
        assert "couldn't be shown" not in page(path) and "left out" not in page(path)

    # Too many event days for one page, with every item readable.
    client.put_item(home, "e2.ics", EVENT.replace("UID:e1", "UID:e2"))
    too_many = "Some events were left out because there are too many to show.</p>"
    with monkeypatch.context() as m:
        m.setattr(calview, "MAX_DAY_ENTRIES", 1)
        for path in events:
            body = page(path)
            assert too_many in body and "couldn't be shown" not in body

    burst = EVENT.replace("UID:e1", "UID:burst").replace("SUMMARY:Dentist <b>", "SUMMARY:Burst").replace(
        "END:VEVENT", "RRULE:FREQ=MINUTELY\r\nEND:VEVENT")
    far = TODO.replace("UID:t1", "UID:far").replace("SUMMARY:Buy milk", "SUMMARY:Far").replace(
        "DUE;VALUE=DATE:20991231", "DUE:99991231T230000Z")
    client.put_item(home, "burst.ics", burst)
    client.put_item(chores, "far.ics", far)
    one_left_out = '<p class="flash" role="status">1 item couldn\'t be shown.</p>'
    for path in events:
        body = page(path)
        assert one_left_out in body
        assert "Dentist" in body and "Burst" not in body
    body = page("/tasks")
    assert one_left_out in body
    assert "Buy milk" in body and "Far" not in body and "1 open" in body

    # The count covers every calendar or task list on the page.
    client.put_item(work, "burst2.ics", burst.replace("UID:burst", "UID:burst2"))
    client.put_item(errands, "far2.ics", far.replace("UID:far", "UID:far2"))
    for path in (*events, "/tasks"):
        assert "2 items couldn't be shown." in page(path)

    # Both sentences on one line.
    monkeypatch.setattr(calview, "MAX_DAY_ENTRIES", 1)
    for path in events:
        assert "2 items couldn't be shown. " + too_many in page(path)


def test_calendar_data_is_only_parsed_in_a_turn(app, monkeypatch):
    freeze_today(monkeypatch)
    c = signed_in(app)
    make_calendar(c, "Home")
    make_calendar(c, "Chores", "tasks")
    client = dav_for(app)
    colls = client.list_collections()
    home, = [x for x in colls if x.events]
    chores, = [x for x in colls if x.tasks]
    client.put_item(home, "e1.ics", EVENT)
    client.put_item(chores, "t1.ics", TODO)
    parse, request = calview._parse, DavClient._request
    parsed, requested = [], []  # whether a turn was held at each call

    def watched_parse(ics):
        parsed.append(calview._turn_lock.locked())
        return parse(ics)

    def watched_request(self, *args, **kwargs):
        requested.append(calview._turn_lock.locked())
        return request(self, *args, **kwargs)

    monkeypatch.setattr(calview, "_parse", watched_parse)
    monkeypatch.setattr(DavClient, "_request", watched_request)
    for path, shown in (("/calendar?month=2026-11", "Dentist"),
                        ("/agenda?start=2026-11-20", "Dentist"),
                        (f"/event?c={home.id}&i=e1.ics", "Dentist"),
                        ("/search?q=dentist", "Dentist"),
                        ("/tasks", "Buy milk")):
        parsed.clear()
        requested.clear()
        r = c.get(path)
        assert r.status_code == 200 and shown in r.get_data(as_text=True), path
        assert parsed and all(parsed), path
        # Waiting for Radicale in a turn would hold up every other calendar page.
        assert requested and not any(requested), path

    client.put_item(chores, "w.ics", series("DUE;VALUE=DATE:20990105", _WEEKLY))
    fields = next(f for _, f, _ in task_forms(c) if f["i"] == "w.ics")
    parsed.clear()
    requested.clear()
    read_lines = icaledit.parse

    def watched_lines(text):
        parsed.append(calview._turn_lock.locked())
        return read_lines(text)

    with monkeypatch.context() as m:
        m.setattr(icaledit, "parse", watched_lines)
        assert c.post("/tasks/complete", data=fields).status_code == 302
    assert len(parsed) == 2 and all(parsed)  # to find the occurrence, and to change it
    assert requested and not any(requested)

    # Writing a time zone's definition takes a turn too, and storing the event doesn't.
    define = calview.vtimezone

    def watched_vtimezone(start, end):
        parsed.append(calview._turn_lock.locked())
        return define(start, end)

    monkeypatch.setattr(calview, "vtimezone", watched_vtimezone)
    parsed.clear()
    requested.clear()
    assert new_event(c, home.id).status_code == 302
    assert parsed == [True]
    assert requested and not any(requested)

    # Editing reads the item in a turn, and writes a definition in it.
    parsed.clear()
    requested.clear()
    fields = edit_fields(c, home, "e1.ics")
    assert parsed == [True]
    assert requested and not any(requested)
    assert save_edit(c, fields, all_day="on").status_code == 302
    fields = edit_fields(c, home, "e1.ics")
    parsed.clear()
    requested.clear()
    # A zone the item has no definition of yet.
    assert save_edit(c, fields, all_day=None, tz="Asia/Tokyo").status_code == 302
    assert parsed == [True, True]  # the item, then the zone's definition
    assert requested and not any(requested)

    # Deleting reads the item in a turn, on the confirmation page and again for the post.
    parsed.clear()
    requested.clear()
    fields = delete_fields(c, home, "e1.ics")
    assert parsed == [True]
    assert requested and not any(requested)
    parsed.clear()
    requested.clear()
    assert c.post("/event/delete", data=fields).status_code == 302
    assert parsed == [True]
    assert requested and not any(requested)


def test_turn_deadline_starts_when_the_turn_does():
    deadlines, holding = [], threading.Event()

    def second():
        holding.wait(10)
        with calview.expansion_turn() as deadline:
            deadlines.append(deadline)

    thread = threading.Thread(target=second, daemon=True)
    thread.start()
    with calview.expansion_turn():
        holding.set()
        time.sleep(0.5)
        assert deadlines == []  # one turn at a time
        released = time.monotonic()
    thread.join(10)
    assert len(deadlines) == 1 and deadlines[0] >= released + calview.PAGE_SECONDS


@pytest.mark.parametrize("body, code, out", [
    # held too long
    ("with calview.expansion_turn():\n    time.sleep(20)\nprint('alive')\n", 1, ""),
    # left in time, normally or by an exception: nothing ends the process later
    ("with calview.expansion_turn():\n    pass\ntime.sleep(2)\nprint('alive')\n", 0, "alive"),
    ("try:\n    with calview.expansion_turn():\n        raise KeyError\n"
     "except KeyError:\n    time.sleep(2)\nprint('alive')\n", 0, "alive"),
])
def test_turn_held_too_long_ends_the_process(body, code, out):
    script = ("import time\nfrom radicale_oauth_webview.web import calview\n"
              "calview.TURN_SECONDS = 1\n" + body)
    r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                       timeout=60)
    assert (r.returncode, r.stdout.strip()) == (code, out), r.stderr
    assert ("Timeout" in r.stderr) == (code == 1), r.stderr


@gunicorn_only
def test_web_image_answers_healthz_while_pages_wait_for_radicale(tmp_path, app):
    release, waiting = threading.Event(), []

    class StalledRadicale(BaseHTTPRequestHandler):
        def do_PROPFIND(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            waiting.append(self.path)
            release.wait(30)
            body = b'<multistatus xmlns="DAV:"/>'
            self.send_response(207)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    stub = ThreadingHTTPServer(("127.0.0.1", 0), StalledRadicale)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    cmd = _web_image_gunicorn_cmd()
    cmd[cmd.index("--bind") + 1] = f"127.0.0.1:{port}"
    env = {**os.environ, "HOME": str(tmp_path), "WEB_SECRET_KEY": app.config["SECRET_KEY"],
           "RADICALE_APPPASS_SERVICE_SECRET": app.radicale["secret"],
           "OIDC_ISSUER": "https://idp.invalid/", "OIDC_CLIENT_ID": "calendar",
           "RADICALE_APPPASS_DB": app.radicale["db"],
           "RADICALE_INTERNAL_URL": f"http://127.0.0.1:{stub.server_port}"}
    cookie = app.session_interface.get_signing_serializer(app).dumps(
        {"user": "alice", "since": int(time.time()), "csrf": "tok",
         "key": app.test_store.session_key("alice", create=True)})
    base = f"http://127.0.0.1:{port}"
    http_client = requests.Session()
    http_client.trust_env = False  # no proxy from the environment
    log = tmp_path / "gunicorn.log"
    with log.open("wb") as out:
        server = subprocess.Popen([sys.executable, "-m", "gunicorn", *cmd[1:]], env=env,
                                  stdout=out, stderr=subprocess.STDOUT)
    statuses = []

    def open_page():
        statuses.append(http_client.get(base + "/calendar", cookies={"cal_session": cookie},
                                        timeout=60).status_code)

    pages = [threading.Thread(target=open_page, daemon=True) for _ in range(3)]
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                http_client.get(base + "/healthz", timeout=5)
                break
            except requests.ConnectionError:
                assert server.poll() is None and time.monotonic() < deadline, log.read_text()
                time.sleep(0.1)
        for page in pages:
            page.start()
        deadline = time.monotonic() + 10
        while len(waiting) < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        # More pages wait for Radicale than there are workers...
        assert len(waiting) == 3, log.read_text()
        # ...and the health check is still answered at once.
        health = http_client.get(base + "/healthz", timeout=2)
        assert health.text == "ok"
        # One request per connection, as with the sync workers.
        assert health.headers["Connection"] == "close"
        assert statuses == []
        release.set()
        for page in pages:
            page.join(30)
        assert statuses == [200, 200, 200], log.read_text()
    finally:
        release.set()
        server.terminate()
        try:
            server.wait(40)
        finally:
            server.kill()
            stub.shutdown()
            stub.server_close()


def test_event_view_rejects_bad_item_names(app):
    c = signed_in(app)
    make_calendar(c, "Home")
    cal = dav_for(app).list_collections()[0]
    assert c.get(f"/event?c={cal.id}&i=../x").status_code == 404
    assert c.get("/event?c=nope&i=a.ics").status_code == 404


def agenda_link(client, url):
    return re.search(rb'<a href="([^"]*)">Agenda</a>', client.get(url).data).group(1)


def back_link(client, url, **kwargs):
    """(href, text) of an event page's link back to the calendar."""
    page = client.get(url, **kwargs)
    assert page.status_code == 200
    assert b"example.com" not in page.data and b"<script" not in page.data
    return re.search(rb'<a href="([^"]*)">\xe2\x80\xb9 ([^<]*)</a>', page.data).groups()


def test_agenda_link_opens_first_day_of_shown_month(app, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 15, 12, tzinfo=tz)

    monkeypatch.setattr(web, "datetime", Clock)
    monkeypatch.setattr(web, "time_now", lambda: int(time.time()))  # for the session's age
    c = signed_in(app)
    assert agenda_link(c, "/calendar?month=2027-02") == b"/agenda?start=2027-02-01"
    # The same month of another year is not the current month.
    assert agenda_link(c, "/calendar?month=2025-11") == b"/agenda?start=2025-11-01"
    assert agenda_link(c, "/calendar?month=2026-11") == b"/agenda"
    assert agenda_link(c, "/calendar") == b"/agenda"


def test_event_back_returns_to_shown_month(app):
    c = signed_in(app)
    make_calendar(c, "Home")
    client = dav_for(app)
    client.put_item(client.list_collections()[0], "e1.ics", EVENT.replace(
        "DTEND;TZID=America/New_York:20261127T160000",
        "DTEND;TZID=America/New_York:20261202T160000"))
    # It starts in November; opened from December, the link goes back to December.
    for month in (b"2026-12", b"2026-11"):
        href = event_href(c.get(f"/calendar?month={month.decode()}").data)
        assert back_link(c, href) == (b"/calendar?month=" + month, b"Back to calendar")


def test_event_back_returns_to_agenda_position(app):
    c = signed_in(app)
    make_calendar(c, "Home")
    client = dav_for(app)
    client.put_item(client.list_collections()[0], "e1.ics", EVENT)
    href = event_href(c.get("/agenda?start=2026-10-20").data)
    assert back_link(c, href) == (b"/agenda?start=2026-10-20", b"Back to agenda")


@pytest.mark.parametrize("query", [
    {}, {"from": "agenda"}, {"from": "month"}, {"at": "2026-12"}, {"at": "2026-12-01"}])
def test_event_back_falls_back_without_parameters(app, query):
    c = signed_in(app)
    make_calendar(c, "Home")
    cal = dav_for(app).list_collections()[0]
    dav_for(app).put_item(cal, "e1.ics", EVENT)
    url = "/event?" + urlencode({"c": cal.id, "i": "e1.ics", **query})
    assert back_link(c, url) == (b"/calendar?month=2026-11", b"Back to calendar")


@pytest.mark.parametrize("origin, at", [
    ("https://example.com/", "2026-12"),
    ("settings", "2026-12"),
    ("settings", "2026-12-01"),
    ("month", "https://example.com/"),
    ("agenda", "https://example.com/"),
    ("month", "//example.com"),
    ("agenda", "//example.com"),
    ("month", "<script>"),
    ("agenda", "<script>"),
    ("month", "2026-13"),
    ("month", "1899-12"),
    ("month", "2201-01"),
    ("month", "2026-12\n"),
    ("month", "2026-12-01"),
    ("agenda", "2026-12"),
    ("agenda", "2026-02-30"),
    ("agenda", "20261201"),
    ("agenda", "2026-12-01\n"),
    ("agenda", "1899-12-31"),
    ("agenda", "2201-01-01"),
])
def test_event_back_ignores_hostile_values(app, origin, at):
    c = signed_in(app)
    make_calendar(c, "Home")
    cal = dav_for(app).list_collections()[0]
    dav_for(app).put_item(cal, "e1.ics", EVENT)
    url = "/event?" + urlencode({"c": cal.id, "i": "e1.ics", "from": origin, "at": at})
    referer = {"Referer": "https://example.com/"}
    assert back_link(c, url, headers=referer) == (b"/calendar?month=2026-11",
                                                  b"Back to calendar")


# -- creating events ---------------------------------------------------------------

def calendar_of(app, user="alice"):
    """(signed-in client, DavClient, a new calendar)."""
    c = signed_in(app, user)
    make_calendar(c, "Home")
    client = dav_for(app, user)
    return c, client, next(x for x in client.list_collections() if x.events)


def new_event(client, calendar_id, **fields):
    """Post the new event form; a field set to None is left out."""
    data = {"csrf": "tok", "c": calendar_id, "tz": "America/New_York", "title": "Lunch",
            "start_date": "2026-11-27", "start_time": "12:00",
            "end_date": "2026-11-27", "end_time": "13:00", **fields}
    return client.post("/event/new", data={k: v for k, v in data.items() if v is not None})


def only_event(client, coll):
    """(item name, stored text) of the calendar's one item."""
    [(name, _)] = client.events(coll, None, None)
    return name, client.get_item(coll, name)


def vevent_lines(ics):
    """The unfolded lines of the one VEVENT of an item."""
    [block] = re.findall(r"^BEGIN:VEVENT\r\n(.*?)^END:VEVENT\r$", ics, re.S | re.M)
    return block.replace("\r\n ", "").splitlines()


def lines_of(ics, *names):
    return sorted(line for line in vevent_lines(ics) if re.split("[;:]", line)[0] in names)


def form_fields(page, action="/event/new"):
    """What a browser would send for the event form as rendered."""
    form = re.search(rf'<form method="post" action="{action}".*?</form>', page, re.S).group(0)
    fields = {}
    for tag in re.findall(r"<input [^>]*>", form):
        name = re.search(r'name="(\w+)"', tag).group(1)
        value = re.search(r'value="([^"]*)"', tag)
        if 'type="checkbox"' not in tag:
            fields[name] = html.unescape(value.group(1)) if value else ""
        elif " checked" in tag:
            fields[name] = "on"
    select = re.search(r'<select name="c">.*?</select>', form, re.S)
    if select:  # the form for an existing event has none
        chosen = (re.search(r'<option value="([^"]*)" selected>', select.group(0))
                  or re.search(r'<option value="([^"]*)"', select.group(0)))
        fields["c"] = chosen.group(1)
    # A browser reads CRLF as LF, then drops one line break right after the tag.
    text = re.search(r"<textarea [^>]*>\n?(.*?)</textarea>",
                     form.replace("\r\n", "\n"), re.S)
    if text:
        fields["description"] = html.unescape(text.group(1))
    return fields


def test_new_event_from_the_month_page(app, caplog):
    c, client, home = calendar_of(app)
    month = c.get("/calendar?month=2027-02").get_data(as_text=True)
    link = html.unescape(re.search(r'href="([^"]*)">New event</a>', month).group(1))
    page = c.get(link).get_data(as_text=True)
    assert "Times are in America/New_York." in page
    assert 'href="/calendar?month=2027-02">\u2039 Back to calendar</a>' in page
    fields = form_fields(page)
    assert fields == {"csrf": "tok", "tz": "America/New_York", "from": "month", "at": "2027-02",
                      "c": home.id, "title": "", "start_date": "2027-02-01",
                      "start_time": "09:00", "end_date": "2027-02-01", "end_time": "10:00",
                      "location": "", "description": ""}

    before = datetime.now(timezone.utc).replace(microsecond=0)
    r = c.post("/event/new", data={**fields, "title": "  Plan,  review; test\\ ",
                                   "location": "Room 1", "description": "Bring:\r\n- notes"})
    after = datetime.now(timezone.utc)
    assert r.status_code == 302 and r.headers["Location"].endswith("/calendar?month=2027-02")

    name, stored = only_event(client, home)
    assert re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\.ics", name)
    assert lines_of(stored, "UID", "SUMMARY", "DTSTART", "DTEND", "LOCATION", "DESCRIPTION",
                    "SEQUENCE", "RRULE") == [
        "DESCRIPTION:Bring:\\n- notes",
        "DTEND;TZID=America/New_York:20270201T100000",
        "DTSTART;TZID=America/New_York:20270201T090000",
        "LOCATION:Room 1",
        "SEQUENCE:0",
        "SUMMARY:Plan\\, review\\; test\\\\",
        "UID:" + name[:-4],
    ]
    for prop in ("DTSTAMP", "LAST-MODIFIED"):
        [line] = lines_of(stored, prop)
        when = datetime.strptime(line.split(":")[1], "%Y%m%dT%H%M%SZ")
        assert before <= when.replace(tzinfo=timezone.utc) <= after, prop
    assert "BEGIN:VTIMEZONE" in stored and "TZID:America/New_York" in stored

    body = c.get("/calendar?month=2027-02").get_data(as_text=True)
    assert "Event created." in body and "Plan, review; test\\" in body and "9am" in body
    assert [line for line in _audit(caplog) if " action=event-" in line] == [
        f'audit action=event-create user="alice" collection="{home.id}" item="{name}"']


def test_new_event_from_the_agenda(app):
    c, client, home = calendar_of(app)
    agenda = c.get("/agenda?start=2027-03-05").get_data(as_text=True)
    link = html.unescape(re.search(r'href="([^"]*)">New event</a>', agenda).group(1))
    page = c.get(link).get_data(as_text=True)
    assert 'href="/agenda?start=2027-03-05">\u2039 Back to agenda</a>' in page
    fields = form_fields(page)
    assert (fields["start_date"], fields["from"]) == ("2027-03-05", "agenda")
    r = c.post("/event/new", data={**fields, "start_date": "2027-03-08",
                                   "end_date": "2027-03-08"})
    assert r.status_code == 302
    assert r.headers["Location"].endswith("/agenda?start=2027-03-08")


def test_new_event_link_needs_a_calendar(app):
    c = signed_in(app)
    make_calendar(c, "Chores", "tasks")
    for path in ("/calendar", "/agenda"):
        page = c.get(path).get_data(as_text=True)
        assert "New event" not in page and "Create one in Settings" in page, path
    r = c.get("/event/new")
    page = r.get_data(as_text=True)
    assert r.status_code == 200 and "Create one in Settings" in page
    assert 'action="/event/new"' not in page


def test_new_event_form_offers_only_calendars(app):
    c, client, home = calendar_of(app)
    make_calendar(c, "Chores", "tasks")
    make_calendar(c, "People", "addressbook")
    page = c.get("/event/new?date=nonsense").get_data(as_text=True)
    assert re.findall(r'<option value="([^"]*)"', page) == [home.id]
    today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    assert form_fields(page)["start_date"] == today


def test_new_event_form_puts_hidden_calendars_last_and_says_so(app):
    c, client, _ = calendar_of(app)
    make_calendar(c, "Work")
    first, second = [x for x in client.list_collections() if x.events]
    app.test_store.set_hidden_calendars("alice", {first.id})
    options = re.findall(r'<option value="([^"]*)">([^<]*)</option>',
                         c.get("/event/new").get_data(as_text=True))
    assert options == [(second.id, second.name), (first.id, first.name + " (hidden)")]


@pytest.mark.parametrize("last, end", [("2026-12-30", "20261231"), ("2027-01-02", "20270103")])
def test_new_all_day_event(app, last, end):
    c, client, home = calendar_of(app)
    # The times are ignored, whatever they hold.
    r = new_event(c, home.id, all_day="on", start_date="2026-12-30", end_date=last,
                  start_time="", end_time="junk")
    assert r.status_code == 302 and r.headers["Location"].endswith("/calendar?month=2026-12")
    _, stored = only_event(client, home)
    assert lines_of(stored, "DTSTART", "DTEND") == [
        "DTEND;VALUE=DATE:" + end, "DTSTART;VALUE=DATE:20261230"]
    assert "VTIMEZONE" not in stored


@pytest.mark.parametrize("zone, day, start, end", [
    *((zone, "2026-11-27", "20261127T120000Z", "20261127T130000Z")
      for zone in ("UTC", "Etc/UTC", "Zulu", "Universal", "Etc/UCT",
                   # Other names whose time is that of UTC. Radicale's parser takes
                   # them for UTC and would add Z to a time that names them.
                   "GMT", "Atlantic/Reykjavik", "Africa/Accra")),
    # UTC's time now, three hours behind it then: the time has to be converted.
    ("America/Danmarkshavn", "1970-07-01", "19700701T150000Z", "19700701T160000Z"),
])
def test_new_event_in_a_zone_with_the_time_of_utc_is_written_with_z(app, zone, day, start, end):
    c, client, home = calendar_of(app)
    r = new_event(c, home.id, tz=zone, start_date=day, end_date=day)
    assert r.status_code == 302
    _, stored = only_event(client, home)
    assert lines_of(stored, "DTSTART", "DTEND") == ["DTEND:" + end, "DTSTART:" + start]
    assert "VTIMEZONE" not in stored


def test_new_events_keep_their_wall_time_across_a_clock_change(app):
    c, client, home = calendar_of(app)
    app.test_store.save_settings("alice", store_mod.UserSettings("Europe/Dublin", 0, True))
    for day in ("2026-03-28", "2026-03-30"):
        assert new_event(c, home.id, tz="Europe/Dublin", title=day, start_date=day,
                         start_time="09:00", end_date=day, end_time="10:00").status_code == 302
    month = c.get("/calendar?month=2026-03").get_data(as_text=True)
    assert re.findall(r'<span class="t">([^<]*)</span> (2026-03-\d\d)', month) == [
        ("09:00", "2026-03-28"), ("09:00", "2026-03-30")]
    starts = sorted(calview.event_detail(ics, timezone.utc).start
                    for ics in _stored_events(client).values())
    assert [s.strftime("%d %H:%M") for s in starts] == ["28 09:00", "30 08:00"]


def test_new_event_at_a_skipped_time_is_moved_forward(app):
    c, client, home = calendar_of(app)
    # In Dublin the clocks go from 01:00 to 02:00 that night.
    r = new_event(c, home.id, tz="Europe/Dublin", start_date="2026-03-29", start_time="01:30",
                  end_date="2026-03-29", end_time="03:00")
    assert r.status_code == 302
    _, stored = only_event(client, home)
    assert lines_of(stored, "DTSTART", "DTEND") == [
        "DTEND;TZID=Europe/Dublin:20260329T030000", "DTSTART;TZID=Europe/Dublin:20260329T023000"]


@pytest.mark.parametrize("end_time, message", [
    # After the start as typed, but not after the start moved to 02:30.
    ("02:15", "The clocks skip the start time, which moves it past the end."),
    ("01:15", "The end is before the start."),
])
def test_new_event_refuses_an_end_before_a_skipped_start(app, end_time, message):
    c, client, home = calendar_of(app)
    r = new_event(c, home.id, tz="Europe/Dublin", start_date="2026-03-29", start_time="01:30",
                  end_date="2026-03-29", end_time=end_time)
    assert r.status_code == 400 and message in r.get_data(as_text=True)
    assert client.events(home, None, None) == []


def test_new_event_without_length_has_no_end_and_no_empty_properties(app):
    c, client, home = calendar_of(app)
    r = new_event(c, home.id, title="  ", location=" ", description=" \r\n ",
                  end_time="12:00")
    assert r.status_code == 302
    _, stored = only_event(client, home)
    assert lines_of(stored, "DTSTART", "DTEND", "SUMMARY", "LOCATION", "DESCRIPTION") == [
        "DTSTART;TZID=America/New_York:20261127T120000"]
    assert "(no title)" in c.get("/calendar?month=2026-11").get_data(as_text=True)


@pytest.mark.parametrize("zone, day", [
    ("Europe/Dublin", "2026-07-01"),
    ("Europe/Dublin", "2026-01-15"),  # many clock changes after the first of its kind
    ("Europe/Dublin", "2050-07-01"),  # after the years a definition usually covers
    ("America/New_York", "1950-07-01"),  # before them
])
def test_new_event_zone_definition_gives_the_time_its_offset(app, zone, day):
    c, client, home = calendar_of(app)
    r = new_event(c, home.id, tz=zone, start_date=day, end_date=day)
    assert r.status_code == 302
    _, stored = only_event(client, home)
    assert lines_of(stored, "DTSTART")[0].startswith(f"DTSTART;TZID={zone}:")
    # Read the definition as a client without its own time zone data would.
    definition = re.search(r"BEGIN:VTIMEZONE\r\n.*?END:VTIMEZONE\r\n", stored, re.S).group(0)
    defined = dateutil.tz.tzical(io.StringIO(definition)).get(zone)
    noon = datetime.fromisoformat(day + "T12:00:00")
    assert (noon.replace(tzinfo=defined).utcoffset()
            == noon.replace(tzinfo=ZoneInfo(zone)).utcoffset())


@pytest.mark.parametrize("fields, message", [
    ({"end_time": "11:59"}, "The end is before the start."),
    ({"end_date": "2026-11-26"}, "The end is before the start."),
    ({"all_day": "on", "end_date": "2026-11-26"}, "The end is before the start."),
    ({"start_date": "2026-02-30"}, "Enter the start date"),
    ({"start_date": "20261127"}, "Enter the start date"),
    ({"end_date": "2201-01-01"}, "Enter the end date"),
    ({"start_date": None}, "Enter the start date"),
    ({"start_time": ""}, "Enter the start time."),
    ({"end_time": "24:00"}, "Enter the end time."),
    ({"end_time": "13:00:00"}, "Enter the end time."),
    ({"tz": "Mars/Olympus"}, "Unknown timezone."),
    ({"tz": "../UTC"}, "Unknown timezone."),
    ({"title": "a\x01b"}, "The title can&#39;t contain control characters."),
    ({"location": "a\x7fb"}, "The location can&#39;t contain control characters."),
    ({"location": "a\uffffb"}, "The location can&#39;t contain control characters."),
    ({"description": "a\x00b"}, "The description can&#39;t contain control characters."),
    ({"description": "a\x9fb"}, "The description can&#39;t contain control characters."),
    ({"description": "a\ufffeb"}, "The description can&#39;t contain control characters."),
    ({"title": "t" * 256}, "The title is longer than 255 characters."),
    ({"location": "l" * 256}, "The location is longer than 255 characters."),
    ({"description": "d" * 4001}, "The description is longer than 4000 characters."),
])
def test_new_event_refuses_bad_input(app, fields, message):
    c, client, home = calendar_of(app)
    r = new_event(c, home.id, **fields)
    assert r.status_code == 400 and message in r.get_data(as_text=True)
    assert client.events(home, None, None) == []


def test_largest_new_event_form_is_accepted(app):
    c, client, home = calendar_of(app)
    wide = "\U0001f600"  # 12 bytes in a form body, the most a character takes
    r = new_event(c, home.id, title=wide * 255, location=wide * 255, description=wide * 4000)
    assert r.status_code == 302
    _, stored = only_event(client, home)
    assert lines_of(stored, "DESCRIPTION") == ["DESCRIPTION:" + wide * 4000]


def test_new_event_description_keeps_tabs_and_line_breaks(app):
    c, client, home = calendar_of(app)
    r = new_event(c, home.id, description="\r\nfirst\tcolumn\rsecond\nthird")
    assert r.status_code == 302
    _, stored = only_event(client, home)
    assert lines_of(stored, "DESCRIPTION") == [
        "DESCRIPTION:\\nfirst\tcolumn\\nsecond\\nthird"]


def test_new_event_text_cannot_add_lines(app):
    c, client, home = calendar_of(app)
    hostile = "x\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nUID:second"
    r = new_event(c, home.id, title=hostile, location=hostile, description=hostile)
    assert r.status_code == 302
    _, stored = only_event(client, home)
    assert stored.count("\r\nBEGIN:VEVENT\r\n") == 1
    assert lines_of(stored, "SUMMARY") == ["SUMMARY:x END:VEVENT BEGIN:VEVENT UID:second"]
    assert lines_of(stored, "DESCRIPTION") == [
        "DESCRIPTION:x\\nEND:VEVENT\\nBEGIN:VEVENT\\nUID:second"]


def test_refused_new_event_form_keeps_what_was_typed_escaped(app):
    c, client, home = calendar_of(app)
    make_calendar(c, EVIL)  # another program may give a calendar any name
    work = next(x for x in client.list_collections() if x.name == EVIL)
    typed = {"c": work.id, "tz": "Asia/Tokyo", "title": EVIL, "location": EVIL,
             "description": "\r\n" + EVIL, "start_date": "2026-11-27", "start_time": "12:00",
             "end_date": "2026-11-27", "end_time": "11:00", "from": "agenda",
             "at": "2026-11-01"}
    r = new_event(c, **{"calendar_id": typed["c"], **typed})
    page = r.get_data(as_text=True)
    assert r.status_code == 400
    assert_escaped(r.data, 4)  # title, location, description and the calendar's name
    assert "Times are in Asia/Tokyo." in page
    assert 'href="/agenda?start=2026-11-01">\u2039 Back to agenda</a>' in page
    assert form_fields(page) == {**typed, "csrf": "tok", "description": "\n" + EVIL}

    page = new_event(c, home.id, all_day="on", tz=EVIL, start_date=EVIL, end_date=EVIL,
                     **{"from": EVIL, "at": EVIL, "start_time": EVIL, "end_time": EVIL})
    assert page.status_code == 400 and b"<x-evil" not in page.data
    fields = form_fields(page.get_data(as_text=True))
    assert [fields[k] for k in ("start_date", "start_time", "end_date", "end_time")] == [EVIL] * 4
    # An unknown zone isn't sent back: the user's own takes its place.
    assert (fields["tz"], fields["all_day"], fields["at"]) == ("America/New_York", "on", EVIL)
    assert _stored_events(client) == {}


@pytest.mark.parametrize("target", ["events of no one", "task list", "address book", ""])
def test_new_event_needs_a_calendar_that_takes_events(app, target):
    c, client, home = calendar_of(app)
    make_calendar(c, "Chores", "tasks")
    make_calendar(c, "People", "addressbook")
    colls = client.list_collections()
    chosen = {"task list": next((x.id for x in colls if x.tasks), ""),
              "address book": next((x.id for x in colls if x.contacts), "")}.get(target, target)
    assert new_event(c, chosen).status_code == 404
    # Refused for the collection, even when the rest of the form is wrong too.
    assert new_event(c, chosen, end_time="").status_code == 404
    lst = next(x for x in colls if x.tasks)
    assert client.events(home, None, None) == [] and client.todos(lst) == []
    assert new_event(c, home.id).status_code == 302  # the form is good: a calendar takes it


def test_new_event_needs_sign_in(app):
    _, client, home = calendar_of(app)
    anonymous = app.test_client()
    r = anonymous.get("/event/new")
    assert r.status_code == 302 and r.headers["Location"] == "/"
    with anonymous.session_transaction() as s:
        s["csrf"] = "tok"  # past the CSRF check, still without a user
    assert new_event(anonymous, home.id).status_code == 401
    assert client.events(home, None, None) == []


def test_new_event_cannot_reach_another_users_calendar(open_app, monkeypatch):
    app = open_app  # Radicale would let bob write alice's items: only the app stops him
    with monkeypatch.context() as m:
        m.setattr("uuid.uuid4", lambda: "alice-only")
        _, alices, private = calendar_of(app)
    bob, bobs, own = calendar_of(app, "bob")
    before = alices.list_collections()

    for cid in ("alice-only", "../alice/alice-only", "/alice/alice-only/"):
        assert new_event(bob, cid).status_code == 404, cid
    assert alices.list_collections() == before
    assert alices.events(private, None, None) == [] and bobs.events(own, None, None) == []
    assert new_event(bob, own.id).status_code == 302  # the same form, for a calendar of his
    assert len(bobs.events(own, None, None)) == 1 and alices.events(private, None, None) == []


def test_new_event_does_not_replace_an_item_of_its_name(app, monkeypatch, caplog):
    c, client, home = calendar_of(app)
    taken = "00000000-0000-4000-8000-000000000000"
    # With the new event's UID too: Radicale would let an unconditional PUT replace it.
    client.put_item(home, taken + ".ics", EVENT.replace("UID:e1", "UID:" + taken))
    before = client.get_item(home, taken + ".ics")
    monkeypatch.setattr("uuid.uuid4", lambda: taken)
    r = new_event(c, home.id, title="Kept in the form")
    page = r.get_data(as_text=True)
    assert r.status_code == 409 and "Press Save to try again." in page
    assert "another device" not in page
    assert form_fields(page)["title"] == "Kept in the form"
    assert only_event(client, home) == (taken + ".ics", before)
    assert [line for line in _audit(caplog) if " action=event-" in line] == []


# -- editing events ----------------------------------------------------------------

def event_ics(*events, extra=()):
    """An item with a VEVENT for each list of lines in ``events``, and the lines
    of ``extra`` before them."""
    blocks = [line for own in events
              for line in ["BEGIN:VEVENT", "UID:e1", "DTSTAMP:20260101T000000Z", *own,
                           "END:VEVENT"]]
    return "".join(line + "\r\n" for line in
                   ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:test", *extra, *blocks,
                    "END:VCALENDAR"])


_BERLIN_ZONE = [
    "BEGIN:VTIMEZONE", "TZID:Europe/Berlin", "X-LIC-LOCATION:Europe/Berlin",
    "BEGIN:DAYLIGHT", "TZOFFSETFROM:+0100", "TZOFFSETTO:+0200", "TZNAME:CEST",
    "DTSTART:19700329T020000", "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU", "END:DAYLIGHT",
    "BEGIN:STANDARD", "TZOFFSETFROM:+0200", "TZOFFSETTO:+0100", "TZNAME:CET",
    "DTSTART:19701025T030000", "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU", "END:STANDARD",
    "END:VTIMEZONE"]
# Everything the form doesn't show, or shows differently from how it is stored.
_KEPT = [
    "CREATED:20250101T000000Z", "CATEGORIES:A,B\\,C", "CATEGORIES:D", "CLASS:PRIVATE",
    "GEO:52.5;13.4", "URL:https://example.com/?a=1&b=2;c=3,4",
    'ORGANIZER;CN="Alice, A.":mailto:alice@example.com',
    'ATTENDEE;PARTSTAT=ACCEPTED;CN="Bob: the builder":mailto:bob@example.com',
    'X-CUSTOM;X-P="a:b;c":val\\,ue;with:stuff', "X-CUSTOM:second",
    "X-LONG:" + "\u00e4\U0001f600 long " * 30,
    "BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:Reminder", "SUMMARY:Alarm", "REPEAT:2",
    "DURATION:PT5M", "TRIGGER:-PT15M", "X-WR-ALARMUID:alarm-1", "END:VALARM"]
_STAMPS = ("DTSTAMP", "LAST-MODIFIED", "SEQUENCE")
RICH = event_ics([
    "SEQUENCE:3", "LAST-MODIFIED:20260101T000000Z",
    'SUMMARY;LANGUAGE=de;ALTREP="https://example.com/s":Planung\\, wichtig',
    'DESCRIPTION;ALTREP="https://example.com/d";LANGUAGE=de:Erste Zeile\\nzweite ' + "x" * 90,
    "X-ALT-DESC;FMTTYPE=text/html:<p>Erste Zeile</p>",
    "LOCATION;LANGUAGE=de:Raum 1",
    'X-APPLE-STRUCTURED-LOCATION;VALUE=URI;X-TITLE="Raum 1":https://example.com/map',
    "DTSTART;TZID=Europe/Berlin:20261127T180000",
    "DTEND;TZID=Europe/Berlin:20261127T190000", *_KEPT], extra=_BERLIN_ZONE)


def saved_event(app, ics):
    """(signed-in client, DavClient, calendar, the stored text) with ``ics`` stored
    as e.ics."""
    c, client, home = calendar_of(app)
    client.put_item(home, "e.ics", ics)
    return c, client, home, client.get_item(home, "e.ics")


def edit_url(home, item="e.ics", **query):
    return "/event/edit?" + urlencode({"c": home.id, "i": item, **query})


def edit_fields(c, home, item="e.ics"):
    page = c.get(edit_url(home, item))
    assert page.status_code == 200
    return form_fields(page.get_data(as_text=True), "/event/edit")


def save_edit(browser, fields, **changes):
    """Post the edit form; a field changed to None is left out."""
    data = {**fields, **changes}
    return browser.post("/event/edit", data={k: v for k, v in data.items() if v is not None})


def line_diff(before, after):
    """(lines only in before, lines only in after), each with its folds. A line
    that moved is in both."""
    old, new = icaledit.split_logical(before), icaledit.split_logical(after)
    removed, added = [], []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, False).get_opcodes():
        if tag != "equal":
            removed += old[i1:i2]
            added += new[j1:j2]
    return removed, added


def edit_diff(before, after):
    """line_diff(), unfolded and sorted, without the lines every change writes,
    which are checked here."""
    removed, added = ([icaledit.unfold(line) for line in lines]
                      for lines in line_diff(before, after))
    stamped = {line.split(":")[0]: line for line in added if line.split(":")[0] in _STAMPS}
    assert sorted(stamped) == sorted(_STAMPS), added
    old = re.search(r"^BEGIN:VEVENT\r$.*?^SEQUENCE:(\d+)\r$", before, re.S | re.M)
    assert stamped["SEQUENCE"] == f"SEQUENCE:{int(old.group(1)) + 1 if old else 1}"
    return (sorted(x for x in removed if x.split(":")[0] not in _STAMPS),
            sorted(x for x in added if x.split(":")[0] not in _STAMPS))


def update_audit(caplog):
    return [line for line in _audit(caplog) if " action=event-update " in line]


def test_edit_event_from_the_event_page(app, caplog):
    c, client, home, before = saved_event(app, RICH)
    month = c.get("/calendar?month=2026-11").data
    page = c.get(event_href(month)).get_data(as_text=True)
    link = html.unescape(re.search(r'<a href="([^"]*)">Edit</a>', page).group(1))
    assert link == edit_url(home, **{"from": "month", "at": "2026-11"})
    form = c.get(link).get_data(as_text=True)
    assert "<h1>Edit event</h1>" in form and "No invitations or updates are sent" in form
    assert "whole series" not in form and '<select name="c">' not in form
    assert 'href="/calendar?month=2026-11">\u2039 Back to calendar</a>' in form
    fields = form_fields(form, "/event/edit")
    etag = client.get_item_with_etag(home, "e.ics")[1]
    assert fields == {
        "csrf": "tok", "tz": "America/New_York", "from": "month", "at": "2026-11",
        "c": home.id, "i": "e.ics", "etag": etag, "title": "Planung, wichtig",
        "start_date": "2026-11-27", "start_time": "12:00",
        "end_date": "2026-11-27", "end_time": "13:00", "location": "Raum 1",
        "description": "Erste Zeile\nzweite " + "x" * 90}

    r = save_edit(c, fields, title="Planning")
    assert r.status_code == 302 and r.headers["Location"] == "/calendar?month=2026-11"
    body = c.get(r.headers["Location"]).get_data(as_text=True)
    assert "Event saved." in body and "Planning" in body
    assert update_audit(caplog) == [
        f'audit action=event-update user="alice" collection="{home.id}" item="e.ics"']


@pytest.mark.parametrize("origin, at, carried", [
    ("agenda", "2026-11-01", True),
    ("evil", "2026-11-01", False),
    ("agenda", "https://evil.example", False),
    ("month", "https://evil.example", False),
])
def test_edit_link_carries_only_a_view_to_go_back_to(app, origin, at, carried):
    c, client, home, before = saved_event(app, EVENT)
    query = {"from": origin, "at": at}
    page = c.get("/event?" + urlencode({"c": home.id, "i": "e.ics", **query}))
    link = re.search(r'<a href="([^"]*)">Edit</a>', page.get_data(as_text=True)).group(1)
    assert html.unescape(link) == edit_url(home, **(query if carried else {}))


@pytest.mark.parametrize("changes, removed, added", [
    ({"title": "  New,  title; "},
     ['SUMMARY;ALTREP="https://example.com/s";LANGUAGE=de:Planung\\, wichtig'],
     ["SUMMARY;LANGUAGE=de:New\\, title\\;"]),
    ({"title": ""},
     ['SUMMARY;ALTREP="https://example.com/s";LANGUAGE=de:Planung\\, wichtig'], []),
    ({"location": "Room 2"},
     ["LOCATION;LANGUAGE=de:Raum 1",
      # Radicale serves the parameter without the quotes.
      "X-APPLE-STRUCTURED-LOCATION;VALUE=URI;X-TITLE=Raum 1:https://example.com/map"],
     ["LOCATION;LANGUAGE=de:Room 2"]),
    ({"description": "New\r\ntext"},
     ['DESCRIPTION;ALTREP="https://example.com/d";LANGUAGE=de:Erste Zeile\\nzweite '
      + "x" * 90, "X-ALT-DESC;FMTTYPE=text/html:<p>Erste Zeile</p>"],
     ["DESCRIPTION;LANGUAGE=de:New\\ntext"]),
    # The times are typed in New York, and stored in Berlin's time.
    ({"start_time": "11:30"},
     ["DTSTART;TZID=Europe/Berlin:20261127T180000"],
     ["DTSTART;TZID=Europe/Berlin:20261127T173000"]),
    ({"end_time": "14:00"},
     ["DTEND;TZID=Europe/Berlin:20261127T190000"],
     ["DTEND;TZID=Europe/Berlin:20261127T200000"]),
    ({"start_date": "2026-12-01", "end_date": "2026-12-02"},
     ["DTEND;TZID=Europe/Berlin:20261127T190000",
      "DTSTART;TZID=Europe/Berlin:20261127T180000"],
     ["DTEND;TZID=Europe/Berlin:20261202T190000",
      "DTSTART;TZID=Europe/Berlin:20261201T180000"]),
    # A timed event without a length has no DTEND.
    ({"end_time": "12:00"}, ["DTEND;TZID=Europe/Berlin:20261127T190000"], []),
    ({"start_time": "13:00"},
     ["DTEND;TZID=Europe/Berlin:20261127T190000",
      "DTSTART;TZID=Europe/Berlin:20261127T180000"],
     ["DTSTART;TZID=Europe/Berlin:20261127T190000"]),
    # A text field that isn't sent is not emptied.
    ({"title": None, "location": None, "description": None, "end_time": "14:00"},
     ["DTEND;TZID=Europe/Berlin:20261127T190000"],
     ["DTEND;TZID=Europe/Berlin:20261127T200000"]),
], ids=["title", "no title", "location", "description", "start", "end", "both",
        "no length", "start onto the end", "fields not sent"])
def test_edit_writes_only_the_lines_of_the_changed_field(app, changes, removed, added):
    c, client, home, before = saved_event(app, RICH)
    assert save_edit(c, edit_fields(c, home), **changes).status_code == 302
    after = client.get_item(home, "e.ics")
    assert edit_diff(before, after) == (sorted(removed), sorted(added))


def _timed(*lines):
    return event_ics(["SUMMARY:x", *lines])


@pytest.mark.parametrize("ics", [
    RICH,
    event_ics(["SUMMARY:Series", "DTSTART;VALUE=DATE:20261127", "RRULE:FREQ=WEEKLY;COUNT=3"],
              ["SUMMARY:Moved", "RECURRENCE-ID;VALUE=DATE:20261204",
               "DTSTART;VALUE=DATE:20261205"]),
    _timed("DTSTART;VALUE=DATE:20261127", "DTEND;VALUE=DATE:20261130"),
    _timed("DTSTART:20261127T120000", "DURATION:PT1H"),
    _timed("DTSTART:20261127T120045Z", "DTEND:20261127T130015Z"),
    _timed("DTSTART;TZID=Nowhere/City:20261127T120000",
           "DTEND;TZID=Nowhere/City:20261127T130000"),
    # Text that the form shows on one line, or can't store any more.
    event_ics(["SUMMARY:  two   spaces\x7f and a DEL ", "LOCATION:a\\nb",
               "DESCRIPTION:\\nfirst\tcolumn\\n\\n", "DTSTART:20261127T120000Z"]),
    _timed("DTSTART:18500101T120000Z", "DTEND:18500101T110000Z"),
    _timed("DTSTART:20261127T120000Z"),
    event_ics(["DTSTART:20261127T120000Z", "SUMMARY:" + "t" * 300,
               "LOCATION:" + "l" * 300, "DESCRIPTION:" + "d" * 4001]),
], ids=["rich", "series", "all day", "duration", "seconds", "unknown zone", "odd text",
        "old and backwards", "no end", "too long"])
def test_saving_an_unchanged_form_writes_nothing(app, monkeypatch, caplog, ics):
    c, client, home, before = saved_event(app, ics)
    etag = client.get_item_with_etag(home, "e.ics")[1]
    fields = edit_fields(c, home)

    def no_write(*args, **kwargs):
        raise AssertionError("nothing changed, so nothing is written")

    monkeypatch.setattr(DavClient, "put_item", no_write)
    r = save_edit(c, fields)
    assert r.status_code == 302
    assert "No changes." in c.get(r.headers["Location"]).get_data(as_text=True)
    assert client.get_item_with_etag(home, "e.ics") == (before, etag)
    assert update_audit(caplog) == []


def test_edit_adds_no_empty_text(app):
    c, client, home, before = saved_event(app, _timed("DTSTART:20261127T120000Z"))
    r = save_edit(c, edit_fields(c, home), location="  ", description=" \r\n ")
    assert "No changes." in c.get(r.headers["Location"]).get_data(as_text=True)
    assert client.get_item(home, "e.ics") == before


def test_edit_leaves_values_that_are_too_long_alone(app):
    long = ["SUMMARY:" + "t" * 256, "LOCATION:" + "l" * 256, "DESCRIPTION:" + "d" * 4001]
    c, client, home, before = saved_event(
        app, event_ics([*long, "DTSTART:20261127T120000Z", "DTEND:20261127T130000Z"]))
    page = c.get(edit_url(home)).get_data(as_text=True)
    assert page.count("Too long to edit here.") == 3
    fields = form_fields(page, "/event/edit")
    assert not {"title", "location", "description"} & set(fields)
    # Sent all the same, they are not taken.
    r = save_edit(c, fields, end_time="09:00", title="short", location="short",
                  description="short")
    assert r.status_code == 302
    after = client.get_item(home, "e.ics")
    assert edit_diff(before, after) == (["DTEND:20261127T130000Z"], ["DTEND:20261127T140000Z"])


@pytest.mark.parametrize("lines, changes, removed, added", [
    # Start and end each keep their own zone.
    (["DTSTART;TZID=Asia/Kolkata:20261127T233000",
      "DTEND;TZID=Europe/London:20261127T200000"],
     {"start_time": "14:00", "end_time": "16:00"},
     ["DTEND;TZID=Europe/London:20261127T200000",
      "DTSTART;TZID=Asia/Kolkata:20261127T233000"],
     ["DTEND;TZID=Europe/London:20261127T210000",
      "DTSTART;TZID=Asia/Kolkata:20261128T003000"]),
    (["DTSTART:20261127T120000Z", "DTEND:20261127T130000Z"],
     {"start_time": "06:00"},
     ["DTSTART:20261127T120000Z"], ["DTSTART:20261127T110000Z"]),
    # Floating: the wall time the form shows is the one stored.
    (["DTSTART:20261127T120000", "DTEND:20261127T130000"],
     {"start_time": "06:00", "end_time": "07:00"},
     ["DTEND:20261127T130000", "DTSTART:20261127T120000"],
     ["DTEND:20261127T070000", "DTSTART:20261127T060000"]),
    # New York skips from 02:00 to 03:00 that night; a floating time stays as typed.
    (["DTSTART:20260308T010000", "DTEND:20260308T040000"], {"start_time": "02:30"},
     ["DTSTART:20260308T010000"], ["DTSTART:20260308T023000"]),
    (["DTSTART;TZID=Nowhere/City:20261127T120000",
      "DTEND;TZID=Nowhere/City:20261127T130000"],
     {"start_time": "06:00"},
     ["DTSTART;TZID=Nowhere/City:20261127T120000"],
     ["DTSTART;TZID=Nowhere/City:20261127T060000"]),
    (["DTSTART;VALUE=DATE:20261127", "DTEND;VALUE=DATE:20261128"],
     {"end_date": "2026-11-29"},
     ["DTEND;VALUE=DATE:20261128"], ["DTEND;VALUE=DATE:20261130"]),
    (["DTSTART;VALUE=DATE:20261127"], {"start_date": "2026-11-25"},
     ["DTSTART;VALUE=DATE:20261127"],
     ["DTEND;VALUE=DATE:20261128", "DTSTART;VALUE=DATE:20261125"]),
    # A DURATION gives way to the end the form shows.
    (["DTSTART:20261127T120000Z", "DURATION:PT2H"], {"start_time": "08:00"},
     ["DTSTART:20261127T120000Z", "DURATION:PT2H"],
     ["DTEND:20261127T140000Z", "DTSTART:20261127T130000Z"]),
    (["DTSTART:20261127T120000Z", "DURATION:PT2H"], {"end_time": "10:00"},
     ["DURATION:PT2H"], ["DTEND:20261127T150000Z"]),
    (["DTSTART;TZID=Asia/Kolkata:20261127T233000"], {"start_time": "12:00"},
     ["DTSTART;TZID=Asia/Kolkata:20261127T233000"],
     ["DTEND;TZID=Asia/Kolkata:20261127T233000",
      "DTSTART;TZID=Asia/Kolkata:20261127T223000"]),
    # A stored end the form could only show as a later one is written as shown.
    (["DTSTART;VALUE=DATE:20261127", "DTEND;VALUE=DATE:20261127"], {"start_date": "2026-11-25"},
     ["DTEND;VALUE=DATE:20261127", "DTSTART;VALUE=DATE:20261127"],
     ["DTEND;VALUE=DATE:20261128", "DTSTART;VALUE=DATE:20261125"]),
    (["DTSTART:20261127T120000Z", "DTEND:20261127T110000Z"], {"start_time": "05:00"},
     ["DTEND:20261127T110000Z", "DTSTART:20261127T120000Z"],
     ["DTEND:20261127T120000Z", "DTSTART:20261127T100000Z"]),
    # 01:15 comes after the first 01:30 that night, so this end is not wrong.
    (["DTSTART:20261101T053000Z", "DTEND:20261101T061500Z"], {"start_time": "00:30"},
     ["DTSTART:20261101T053000Z"], ["DTSTART:20261101T043000Z"]),
    # An end typed as the form shows the start: without the seconds, or as the
    # second of two times, neither of which the form says.
    (["DTSTART:20261127T120045Z", "DTEND:20261127T130015Z"], {"end_time": "07:00"},
     ["DTEND:20261127T130015Z"], []),
    (["DTSTART:20261101T063000Z", "DTEND:20261101T070000Z"], {"end_time": "01:30"},
     ["DTEND:20261101T070000Z"], []),
], ids=["two zones", "utc", "floating", "floating skipped", "unknown zone", "all day",
        "all day without end", "duration start", "duration end", "start without end",
        "all day of no days", "end before start", "end in the second hour",
        "no length with seconds", "no length in the second hour"])
def test_edit_keeps_the_kind_and_zone_of_each_time(app, lines, changes, removed, added):
    kept = ["SUMMARY:x", *_KEPT]
    c, client, home, before = saved_event(app, event_ics([*kept, *lines]))
    r = save_edit(c, edit_fields(c, home), **changes)
    assert r.status_code == 302
    assert edit_diff(before, client.get_item(home, "e.ics")) == (removed, added)


def test_edit_keeps_the_entered_wall_time_across_a_clock_change(app):
    c, client, home, before = saved_event(app, _timed(
        "DTSTART;TZID=Europe/Dublin:20260328T090000",
        "DTEND;TZID=Europe/Dublin:20260328T100000"))
    app.test_store.save_settings("alice", store_mod.UserSettings("Europe/Dublin", 0, True))
    fields = edit_fields(c, home)
    assert save_edit(c, fields, start_date="2026-03-30", end_date="2026-03-30").status_code == 302
    after = client.get_item(home, "e.ics")
    assert edit_diff(before, after) == (
        ["DTEND;TZID=Europe/Dublin:20260328T100000",
         "DTSTART;TZID=Europe/Dublin:20260328T090000"],
        ["DTEND;TZID=Europe/Dublin:20260330T100000",
         "DTSTART;TZID=Europe/Dublin:20260330T090000"])
    assert calview.event_detail(after, timezone.utc).start.hour == 8  # it was 9 in winter


@pytest.mark.parametrize("zone, lines", [
    ("America/New_York", ["DTSTART;TZID=America/New_York:20261127T090000",
                          "DTEND;TZID=America/New_York:20261128T100000"]),
    ("UTC", ["DTEND:20261128T100000Z", "DTSTART:20261127T090000Z"]),
])
def test_edit_all_day_to_times_of_day(app, zone, lines):
    c, client, home, before = saved_event(app, event_ics(
        ["SUMMARY:x", "DTSTART;VALUE=DATE:20261127", "DTEND;VALUE=DATE:20261129", *_KEPT]))
    app.test_store.save_settings("alice", store_mod.UserSettings(zone, 0, True))
    fields = edit_fields(c, home)
    assert (fields.pop("all_day"), fields["start_time"], fields["end_time"],
            fields["end_date"]) == ("on", "09:00", "10:00", "2026-11-28")
    assert save_edit(c, fields).status_code == 302
    after = client.get_item(home, "e.ics")
    removed, added = edit_diff(before, after)
    assert removed == ["DTEND;VALUE=DATE:20261129", "DTSTART;VALUE=DATE:20261127"]
    # Radicale serves the added definition with its own lines, apart from the event's.
    definition = re.findall(r"BEGIN:VTIMEZONE\r\n.*?END:VTIMEZONE\r\n", after, re.S)
    if zone == "UTC":
        assert definition == [] and added == sorted(lines)
    else:
        assert len(definition) == 1 and f"TZID:{zone}\r\n" in definition[0]
        assert [x for x in added if x.startswith(("DTSTART;TZID", "DTEND"))] == sorted(lines)
        assert set(added) - set(lines) <= set(icaledit.split_logical(definition[0]))


def test_edit_keeps_an_existing_time_zone_definition(app):
    c, client, home, before = saved_event(app, event_ics(
        ["SUMMARY:x", "DTSTART;VALUE=DATE:20261127"], extra=_BERLIN_ZONE))
    app.test_store.save_settings("alice", store_mod.UserSettings("Europe/Berlin", 0, True))
    assert save_edit(c, edit_fields(c, home), all_day=None).status_code == 302
    assert edit_diff(before, client.get_item(home, "e.ics")) == (
        ["DTSTART;VALUE=DATE:20261127"],
        ["DTEND;TZID=Europe/Berlin:20261127T100000",
         "DTSTART;TZID=Europe/Berlin:20261127T090000"])


@pytest.mark.parametrize("end", [["DTEND;TZID=Asia/Tokyo:20261128T150000"],
                                 ["DURATION:P1D"]])
def test_edit_times_of_day_to_all_day(app, end):
    c, client, home, before = saved_event(app, event_ics(
        ["SUMMARY:x", "DTSTART;TZID=Asia/Tokyo:20261128T030000", *end, *_KEPT]))
    fields = edit_fields(c, home)
    # In New York it starts the day before.
    assert (fields["start_date"], fields["end_date"]) == ("2026-11-27", "2026-11-28")
    assert save_edit(c, fields, all_day="on").status_code == 302
    removed, added = edit_diff(before, client.get_item(home, "e.ics"))
    assert removed == sorted(["DTSTART;TZID=Asia/Tokyo:20261128T030000", *end])
    assert added == ["DTEND;VALUE=DATE:20261129", "DTSTART;VALUE=DATE:20261127"]


# A weekly series with a skipped week and a changed occurrence.
SERIES = event_ics(
    ["SEQUENCE:2", "SUMMARY:Standup", "RRULE:FREQ=WEEKLY;COUNT=4",
     "DTSTART;TZID=America/New_York:20261106T090000",
     "DTEND;TZID=America/New_York:20261106T093000",
     "EXDATE;TZID=America/New_York:20261113T090000", *_KEPT],
    ["SEQUENCE:5", "SUMMARY:Moved", "RECURRENCE-ID;TZID=America/New_York:20261120T090000",
     "DTSTART;TZID=America/New_York:20261119T110000",
     "DTEND;TZID=America/New_York:20261119T113000", "X-O:1"])


@pytest.mark.parametrize("changes, removed, added", [
    ({"title": "Daily"}, ["SUMMARY:Standup"], ["SUMMARY:Daily"]),
    ({"end_time": "09:45"}, ["DTEND;TZID=America/New_York:20261106T093000"],
     ["DTEND;TZID=America/New_York:20261106T094500"]),
])
def test_edit_series_changes_the_series_and_keeps_its_exceptions(app, changes, removed, added):
    c, client, home, before = saved_event(app, SERIES)
    page = c.get(edit_url(home)).get_data(as_text=True)
    assert ("Editing changes the whole series. Occurrences changed individually keep their "
            "own details.") in page
    assert "Starts: Fri, Nov 6, 2026 \u00b7 9am." in page
    assert 'name="start_date"' not in page and 'name="all_day"' not in page
    assert save_edit(c, form_fields(page, "/event/edit"), **changes).status_code == 302
    after = client.get_item(home, "e.ics")
    assert edit_diff(before, after) == (removed, added)
    # The changed occurrence is still shown in its place.
    month = c.get("/calendar?month=2026-11").get_data(as_text=True)
    assert "Moved" in month


def test_edit_notices_attendees_of_a_changed_occurrence(app):
    c, client, home, before = saved_event(app, event_ics(
        ["SUMMARY:x", "DTSTART:20261127T120000Z", "RRULE:FREQ=WEEKLY;COUNT=3"],
        ["SUMMARY:x", "RECURRENCE-ID:20261204T120000Z", "DTSTART:20261205T120000Z",
         "ATTENDEE:mailto:bob@example.com"]))
    assert "No invitations or updates are sent" in c.get(edit_url(home)).get_data(as_text=True)


def test_edit_end_of_an_all_day_series_that_cannot_be_moved(app):
    c, client, home, before = saved_event(app, _timed(
        "DTSTART;VALUE=DATE:20261127", "DTEND;VALUE=DATE:20261128", "RRULE:FREQ=WEEKLY;BYDAY=FR"))
    page = c.get(edit_url(home)).get_data(as_text=True)
    assert "Starts: Fri, Nov 27, 2026 \u00b7 all day." in page
    assert 'type="time"' not in page and 'name="start_date"' not in page
    fields = form_fields(page, "/event/edit")
    assert save_edit(c, fields, end_date="2026-11-28").status_code == 302
    assert edit_diff(before, client.get_item(home, "e.ics")) == (
        ["DTEND;VALUE=DATE:20261128"], ["DTEND;VALUE=DATE:20261129"])


def test_edit_form_for_dates_the_inputs_would_not_take_has_no_limits(app):
    # A browser refuses to send a form holding a date outside min and max.
    c, client, home, before = saved_event(app, _timed(
        "DTSTART:18500101T120000Z", "DTEND:18500101T130000Z"))
    page = c.get(edit_url(home)).get_data(as_text=True)
    assert 'min="' not in page
    assert save_edit(c, form_fields(page, "/event/edit"), title="y").status_code == 302
    assert edit_diff(before, client.get_item(home, "e.ics")) == (["SUMMARY:x"], ["SUMMARY:y"])
    client.put_item(home, "f.ics", EVENT.replace("UID:e1", "UID:f"))
    assert c.get(edit_url(home, "f.ics")).data.count(b'min="1900-01-01"') == 2


@pytest.mark.parametrize("lines", [
    ["RRULE:FREQ=WEEKLY;BYDAY=FR"],
    ["RRULE:FREQ=WEEKLY;UNTIL=20261225T120000Z"],
    ["RRULE:FREQ=MONTHLY;BYMONTHDAY=27"],
    ["RRULE:FREQ=HOURLY;COUNT=3"],
    ["RRULE:FREQ=WEEKLY;COUNT=2", "RRULE:FREQ=DAILY;COUNT=2"],
    ["RRULE:FREQ=WEEKLY", "EXDATE:20261204T120000Z"],
    ["RRULE:FREQ=WEEKLY", "RDATE:20261201T120000Z"],
    ["RDATE:20261201T120000Z"],
    [],  # with a changed occurrence, below
])
def test_edit_cannot_move_the_start_of_an_irregular_series(app, lines):
    changed = [] if lines else [["RECURRENCE-ID:20261204T120000Z",
                                 "DTSTART:20261205T120000Z"]]
    master = ["SUMMARY:x", "DTSTART:20261127T120000Z", "DTEND:20261127T130000Z",
              *(lines or ["RRULE:FREQ=WEEKLY"])]
    c, client, home, before = saved_event(app, event_ics(master, *changed))
    page = c.get(edit_url(home)).get_data(as_text=True)
    assert 'name="start_date"' not in page and "can&#39;t be changed here" not in page
    assert "The start of this series can't be changed here." in page
    fields = form_fields(page, "/event/edit")
    # Forged fields for the start are ignored.
    forged = {"start_date": "2026-11-20", "start_time": "03:00", "all_day": "on"}
    r = save_edit(c, fields, **forged)
    assert r.status_code == 302
    assert client.get_item(home, "e.ics") == before
    assert save_edit(c, fields, title="y", **forged).status_code == 302
    assert edit_diff(before, client.get_item(home, "e.ics")) == (["SUMMARY:x"], ["SUMMARY:y"])


@pytest.mark.parametrize("rule", [
    "RRULE:FREQ=DAILY", "RRULE:FREQ=WEEKLY;COUNT=3;INTERVAL=2;WKST=SU",
    "RRULE:FREQ=MONTHLY;COUNT=2", "RRULE:FREQ=YEARLY"])
def test_edit_moves_a_plain_series(app, rule):
    c, client, home, before = saved_event(app, _timed(
        "DTSTART:20261127T120000Z", "DTEND:20261127T130000Z", rule))
    page = c.get(edit_url(home)).get_data(as_text=True)
    assert "whole series" in page
    r = save_edit(c, form_fields(page, "/event/edit"), start_time="06:00")
    assert r.status_code == 302
    assert edit_diff(before, client.get_item(home, "e.ics")) == (
        ["DTSTART:20261127T120000Z"], ["DTSTART:20261127T110000Z"])


@pytest.mark.parametrize("changes, message", [
    ({"end_time": "11:59"}, "The end is before the start."),
    ({"start_time": "13:01"}, "The end is before the start."),
    ({"end_date": "2026-11-26"}, "The end is before the start."),
    ({"all_day": "on", "end_date": "2026-11-26"}, "The end is before the start."),
    ({"start_date": "2026-02-30"}, "Enter the start date"),
    ({"end_date": "2201-01-01"}, "Enter the end date"),
    ({"start_date": None}, "Enter the start date"),
    ({"start_time": ""}, "Enter the start time."),
    ({"end_time": "24:00"}, "Enter the end time."),
    ({"tz": "Mars/Olympus", "title": "y"}, "Unknown timezone."),
    # New York skips from 02:00 to 03:00 that night.
    ({"start_date": "2026-03-08", "start_time": "02:30", "end_date": "2026-03-08",
      "end_time": "03:15"}, "The clocks skip the start time, which moves it past the end."),
    ({"title": "a\x01b"}, "The title can&#39;t contain control characters."),
    ({"location": "l" * 256}, "The location is longer than 255 characters."),
    ({"description": "d" * 4001}, "The description is longer than 4000 characters."),
    # A good change next to a bad one is not stored either.
    ({"title": "y", "end_time": ""}, "Enter the end time."),
])
def test_edit_refuses_bad_input(app, caplog, changes, message):
    c, client, home, before = saved_event(app, RICH)
    fields = edit_fields(c, home)
    r = save_edit(c, fields, **changes)
    page = r.get_data(as_text=True)
    assert r.status_code == 400 and message in page and "<h1>Edit event</h1>" in page
    assert client.get_item(home, "e.ics") == before
    assert update_audit(caplog) == []


def test_refused_edit_form_keeps_what_was_typed_escaped(app):
    c, client, home, before = saved_event(app, RICH)
    fields = edit_fields(c, home)
    typed = {**fields, "title": EVIL, "location": EVIL, "description": "\n" + EVIL,
             "end_time": "01:00", "from": "agenda", "at": "2026-11-01"}
    r = save_edit(c, typed)
    page = r.get_data(as_text=True)
    assert r.status_code == 400
    assert_escaped(r.data, 3)
    assert 'href="/agenda?start=2026-11-01">\u2039 Back to agenda</a>' in page
    assert form_fields(page, "/event/edit") == typed
    assert client.get_item(home, "e.ics") == before


# New York shows 01:00 to 02:00 twice on November 1 and skips 02:00 to 03:00 on
# March 8. Both events start at a time that the form can't tell apart from another.
_SECOND_HOUR = ["DTSTART:20261101T063000Z", "DTEND:20261101T070000Z"]  # 01:30 to 02:00
_SKIPPED_START = ["DTSTART;TZID=America/New_York:20260308T023000",
                  "DTEND;TZID=America/New_York:20260308T040000"]


@pytest.mark.parametrize("lines, end_time, message", [
    (_SECOND_HOUR, "01:45", "The clocks show that time twice. An end typed here means the "
                            "first time, which is before the start."),
    (_SECOND_HOUR, "00:45", "The end is before the start."),
    (_SKIPPED_START, "03:00", "The clocks skip the start time, which moves it past the end."),
], ids=["second hour", "before", "skipped"])
def test_edit_says_why_an_end_is_before_an_unchanged_start(app, lines, end_time, message):
    c, client, home, before = saved_event(app, _timed(*lines))
    r = save_edit(c, edit_fields(c, home), end_time=end_time)
    assert r.status_code == 400 and message in r.get_data(as_text=True)
    assert client.get_item(home, "e.ics") == before


def test_edit_of_an_event_at_the_last_moment_is_refused(app, caplog):
    # The unchanged end has no UTC time, which comparing the two ends needs.
    c, client, home, before = saved_event(app, _timed("DTSTART;TZID=Etc/GMT+12:99991231T235900"))
    app.test_store.save_settings("alice", store_mod.UserSettings("Etc/GMT+12", 0, True))
    r = save_edit(c, edit_fields(c, home), start_date="2026-01-01")
    assert r.status_code == 400
    assert "This event can&#39;t be changed here." in r.get_data(as_text=True)
    assert client.get_item(home, "e.ics") == before
    assert update_audit(caplog) == []


def test_edit_refuses_a_time_the_events_zone_shows_twice(app):
    c, client, home, before = saved_event(app, _timed(
        "DTSTART;TZID=Europe/Dublin:20261025T000000",
        "DTEND;TZID=Europe/Dublin:20261025T030000"))
    app.test_store.save_settings("alice", store_mod.UserSettings("UTC", 0, True))
    fields = edit_fields(c, home)
    # 01:30 UTC is the second 01:30 in Dublin that night; 00:30 is the first.
    r = save_edit(c, fields, start_date="2026-10-25", start_time="01:30")
    assert r.status_code == 400 and "show that time twice" in r.get_data(as_text=True)
    assert client.get_item(home, "e.ics") == before
    assert save_edit(c, fields, start_date="2026-10-25", start_time="00:30").status_code == 302
    assert edit_diff(before, client.get_item(home, "e.ics")) == (
        ["DTSTART;TZID=Europe/Dublin:20261025T000000"],
        ["DTSTART;TZID=Europe/Dublin:20261025T013000"])


@pytest.mark.parametrize("when", ["before the post", "between its read and its write",
                                  "deleted"])
def test_edit_of_an_event_changed_on_a_device_is_409(app, monkeypatch, caplog, when):
    c, client, home, before = saved_event(app, RICH)
    fields = edit_fields(c, home)
    put = DavClient.put_item
    device = before.replace("Planung", "Device")
    if when == "deleted":
        client.delete_item(home, "e.ics", fields["etag"])
    elif when == "before the post":
        put(client, home, "e.ics", device, fields["etag"])
    else:
        read = DavClient.get_item_with_etag

        def device_saves_after_the_read(self, coll, item):
            found = read(self, coll, item)
            monkeypatch.setattr(DavClient, "get_item_with_etag", read)  # only once
            put(client, coll, item, device, found[1])
            return found

        monkeypatch.setattr(DavClient, "get_item_with_etag", device_saves_after_the_read)
    r = save_edit(c, fields, title="Web")
    assert r.status_code == 409 and b"Changed on another device" in r.data
    if when == "deleted":
        assert client.events(home, None, None) == []
    else:
        stored = client.get_item(home, "e.ics")
        assert "Device" in stored and "Web" not in stored
    assert update_audit(caplog) == []


# Items a new line can't be written into: a parameter that would be kept holds a
# lone CR, which newer Radicale versions refuse to store, and blocks nested too
# deeply to be written again.
@pytest.mark.parametrize("old, new", [
    ("SUMMARY:x", 'SUMMARY;X-P="a\rb":x'),
    ("END:VEVENT", "BEGIN:X-A\r\n" * 3000 + "END:X-A\r\n" * 3000 + "END:VEVENT"),
], ids=["lone CR", "deeply nested"])
def test_edit_of_an_item_that_cannot_be_written_is_refused(app, monkeypatch, caplog, old, new):
    c, client, home, before = saved_event(app, _timed("DTSTART:20261127T120000Z"))
    fields = edit_fields(c, home)
    read, written = DavClient.get_item_with_etag, []
    # Radicale can't be relied on to store these, so hand them to the app as if it had.
    with monkeypatch.context() as m:
        m.setattr(DavClient, "get_item_with_etag",
                  lambda self, coll, item: (before.replace(old, new), read(self, coll, item)[1]))
        m.setattr(DavClient, "put_item", lambda *args: written.append(args))
        r = save_edit(c, fields, title="y")
    assert r.status_code == 400
    assert "This event can&#39;t be changed here." in r.get_data(as_text=True)
    assert written == [] and update_audit(caplog) == []
    assert client.get_item(home, "e.ics") == before


def test_edit_needs_an_event_of_its_own(app):
    c, client, home, before = saved_event(app, event_ics(
        ["SUMMARY:Only a change", "RECURRENCE-ID:20261127T120000Z",
         "DTSTART:20261127T130000Z"]))
    etag = client.get_item_with_etag(home, "e.ics")[1]
    client.put_item(home, "t.ics", TODO)
    month = c.get("/calendar?month=2026-11").data
    page = c.get(event_href(month)).get_data(as_text=True)
    assert "Only a change" in page and ">Edit</a>" not in page
    for item, tag in (("e.ics", etag), ("t.ics", client.get_item_with_etag(home, "t.ics")[1])):
        assert c.get(edit_url(home, item)).status_code == 404, item
        r = save_edit(c, {"csrf": "tok", "c": home.id, "i": item, "etag": tag,
                          "tz": "UTC", "title": "y"})
        assert r.status_code == 404, item
    assert client.get_item(home, "e.ics") == before
    client.put_item(home, "ok.ics", EVENT.replace("UID:e1", "UID:ok"))
    assert c.get(edit_url(home, "ok.ics")).status_code == 200
    make_calendar(c, "Chores", "tasks")
    lst, = [x for x in client.list_collections() if x.tasks]
    client.put_item(lst, "ok.ics", EVENT)
    page = c.get("/event?" + urlencode({"c": lst.id, "i": "ok.ics"})).get_data(as_text=True)
    assert "Dentist" in page and ">Edit</a>" not in page


@pytest.mark.parametrize("target, status", [
    ({"i": "../x"}, 404),
    ({"i": ""}, 404),
    ({"etag": ""}, 400),
    ({"etag": "*"}, 400),
    ({"c": "no-such-calendar"}, 404),
    ({"c": "task list"}, 404),  # even an event that is stored there
    ({"c": "address book"}, 404),
])
def test_edit_refuses_bad_targets(app, target, status):
    c, client, home, before = saved_event(app, EVENT)
    make_calendar(c, "Chores", "tasks")
    make_calendar(c, "People", "addressbook")
    colls = client.list_collections()
    lst, = [x for x in colls if x.tasks]
    client.put_item(lst, "e.ics", EVENT)
    fields = edit_fields(c, home)
    ids = {"task list": lst.id, "address book": next(x.id for x in colls if x.contacts)}
    fields.update({k: ids.get(v, v) for k, v in target.items()})
    assert save_edit(c, fields, title="y").status_code == status
    if status == 404:
        assert c.get("/event/edit?" + urlencode(
            {"c": fields["c"], "i": fields["i"]})).status_code == 404
    assert client.get_item(home, "e.ics") == before == client.get_item(lst, "e.ics")


def test_edit_needs_sign_in(app):
    _, client, home, before = saved_event(app, EVENT)
    anonymous = app.test_client()
    r = anonymous.get(edit_url(home))
    assert r.status_code == 302 and r.headers["Location"] == "/"
    with anonymous.session_transaction() as s:
        s["csrf"] = "tok"  # past the CSRF check, still without a user
    r = save_edit(anonymous, {"csrf": "tok", "c": home.id, "i": "e.ics", "title": "y",
                              "etag": client.get_item_with_etag(home, "e.ics")[1]})
    assert r.status_code == 401
    assert client.get_item(home, "e.ics") == before


def test_edit_cannot_reach_another_users_event(open_app, monkeypatch):
    app = open_app  # Radicale would let bob write alice's items: only the app stops him
    with monkeypatch.context() as m:
        m.setattr("uuid.uuid4", lambda: "alice-only")
        _, alices, private, before = saved_event(app, EVENT)
    bob, bobs, own = calendar_of(app, "bob")
    bobs.put_item(own, "e.ics", EVENT)
    etag = alices.get_item_with_etag(private, "e.ics")[1]
    fields = edit_fields(bob, own)
    assert fields["etag"] == etag  # the same text, so only the path tells them apart

    for cid, item in (("alice-only", "e.ics"), ("../alice/alice-only", "e.ics"),
                      ("/alice/alice-only/", "e.ics"),
                      (own.id, "../../alice/alice-only/e.ics")):
        assert bob.get("/event/edit?" + urlencode({"c": cid, "i": item})).status_code == 404
        assert save_edit(bob, fields, c=cid, i=item, title="y").status_code == 404, (cid, item)
    assert alices.get_item(private, "e.ics") == before
    assert save_edit(bob, fields, title="y").status_code == 302  # his own takes it
    assert "SUMMARY:y" in bobs.get_item(own, "e.ics")
    assert alices.get_item(private, "e.ics") == before


# -- deleting events ---------------------------------------------------------------

def delete_url(home, item="e.ics", **query):
    return "/event/delete?" + urlencode({"c": home.id, "i": item, **query})


def delete_fields(c, home, item="e.ics", **query):
    page = c.get(delete_url(home, item, **query))
    assert page.status_code == 200
    return form_fields(page.get_data(as_text=True), "/event/delete")


def delete_audit(caplog):
    return [line for line in _audit(caplog) if " action=event-delete " in line]


def test_delete_event_from_the_event_page(app, caplog):
    c, client, home, before = saved_event(app, EVENT)
    month = c.get("/calendar?month=2026-11").data
    page = c.get(event_href(month)).get_data(as_text=True)
    link = html.unescape(re.search(r'<a class="danger" href="([^"]*)">Delete</a>', page).group(1))
    assert link == delete_url(home, **{"from": "month", "at": "2026-11"})

    confirm = c.get(link).get_data(as_text=True)
    assert "Delete \u201cDentist &lt;b&gt;\u201d?" in confirm
    assert "<dt>When</dt><dd>Fri, Nov 27, 2026 \u00b7 3pm \u2013 4pm</dd>" in confirm
    assert '"></span>Home</dd>' in confirm and "It can't be undone." in confirm
    assert "every occurrence" not in confirm and "has attendees" not in confirm
    assert 'href="/calendar?month=2026-11">Cancel</a>' in confirm
    assert 'href="/calendar?month=2026-11">\u2039 Back to calendar</a>' in confirm
    assert client.get_item(home, "e.ics") == before  # asking deletes nothing
    fields = form_fields(confirm, "/event/delete")
    assert fields == {"csrf": "tok", "c": home.id, "i": "e.ics", "from": "month",
                      "at": "2026-11", "etag": client.get_item_with_etag(home, "e.ics")[1]}
    assert delete_audit(caplog) == []

    r = c.post("/event/delete", data=fields)
    assert r.status_code == 302 and r.headers["Location"] == "/calendar?month=2026-11"
    assert client.events(home, None, None) == []
    body = c.get(r.headers["Location"]).get_data(as_text=True)
    assert "Event deleted." in body and "Dentist" not in body
    assert delete_audit(caplog) == [
        f'audit action=event-delete user="alice" collection="{home.id}" item="e.ics"']


@pytest.mark.parametrize("origin, at, location", [
    ("agenda", "2026-10-01", "/agenda?start=2026-10-01"),
    ("", "", "/calendar?month=2026-11"),  # the event's own month
    ("https://evil.example", "2026-10-01", "/calendar?month=2026-11"),
    ("agenda", "https://evil.example", "/calendar?month=2026-11"),
])
def test_delete_returns_only_to_a_view_of_this_app(app, origin, at, location):
    c, client, home, before = saved_event(app, EVENT)
    fields = delete_fields(c, home)
    r = c.post("/event/delete", data={**fields, "from": origin, "at": at})
    assert r.status_code == 302 and r.headers["Location"] == location
    assert client.events(home, None, None) == []


_CHANGE = ["SUMMARY:Moved", "RECURRENCE-ID:20261204T120000Z", "DTSTART:20261204T130000Z"]


@pytest.mark.parametrize("events, series, editable", [
    ([["SUMMARY:Weekly", "DTSTART:20261127T120000Z", "RRULE:FREQ=WEEKLY"], _CHANGE], True, True),
    ([["SUMMARY:Twice", "DTSTART:20261127T120000Z", "RDATE:20261204T120000Z"]], True, True),
    ([["SUMMARY:Once", "DTSTART:20261127T120000Z"], _CHANGE], True, True),
    # Only a changed occurrence of a series, as after an invitation to that one.
    ([_CHANGE], False, False),
], ids=["series with a change", "extra date", "a change without a rule",
        "only a changed occurrence"])
def test_delete_says_when_every_occurrence_goes(app, events, series, editable):
    c, client, home, before = saved_event(app, event_ics(*events))
    month = c.get("/calendar?month=2026-12").data
    page = c.get(event_href(month)).get_data(as_text=True)
    assert (">Edit</a>" in page) is editable
    link = html.unescape(re.search(r'<a class="danger" href="([^"]*)">Delete</a>', page).group(1))
    confirm = c.get(link).get_data(as_text=True)
    assert ("every occurrence is deleted" in confirm) is series
    assert client.get_item(home, "e.ics") == before
    assert c.post("/event/delete",
                  data=form_fields(confirm, "/event/delete")).status_code == 302
    assert client.events(home, None, None) == []


def test_delete_shows_where_a_series_starts_and_that_attendees_are_not_told(app):
    c, client, home, before = saved_event(app, event_ics(
        ["SUMMARY:Planning", "DTSTART;VALUE=DATE:20261127", "RRULE:FREQ=WEEKLY"],
        ["SUMMARY:Planning", "RECURRENCE-ID;VALUE=DATE:20261204",
         "DTSTART;VALUE=DATE:20261205", "ATTENDEE:mailto:bob@example.com"]))
    confirm = c.get(delete_url(home)).get_data(as_text=True)
    assert "<dt>Series starts</dt><dd>Fri, Nov 27, 2026 \u00b7 all day</dd>" in confirm
    assert "has attendees. No cancellation or reply is sent" in confirm


def test_delete_page_escapes_the_event_and_calendar_names(app):
    c = signed_in(app)
    make_calendar(c, EVIL)
    client = dav_for(app)
    home, = client.list_collections()
    client.put_item(home, "e.ics", event_ics(["SUMMARY:<x-evil>\"'&</style>",
                                              "DTSTART:20261127T120000Z"]))
    r = c.get(delete_url(home))
    assert r.status_code == 200
    assert_escaped(r.data, 3)  # the page's title, its heading and the calendar


@pytest.mark.parametrize("when", ["before the post", "between its read and its write",
                                  "deleted"])
def test_delete_of_an_event_changed_on_a_device_is_409(app, monkeypatch, caplog, when):
    c, client, home, before = saved_event(app, EVENT)
    fields = delete_fields(c, home)
    put = DavClient.put_item
    device = before.replace("Dentist", "Device")
    if when == "deleted":
        client.delete_item(home, "e.ics", fields["etag"])
    elif when == "before the post":
        put(client, home, "e.ics", device, fields["etag"])
    else:
        read = DavClient.get_item_with_etag

        def device_saves_after_the_read(self, coll, item):
            found = read(self, coll, item)
            monkeypatch.setattr(DavClient, "get_item_with_etag", read)  # only once
            put(client, coll, item, device, found[1])
            return found

        monkeypatch.setattr(DavClient, "get_item_with_etag", device_saves_after_the_read)
    r = c.post("/event/delete", data=fields)
    assert r.status_code == 409 and b"Changed on another device" in r.data
    if when == "deleted":
        assert client.events(home, None, None) == []
    else:
        assert "Device" in client.get_item(home, "e.ics")
    assert delete_audit(caplog) == []


@pytest.mark.parametrize("target, status", [
    ({"i": "../x"}, 404),
    ({"i": ""}, 404),
    ({"etag": ""}, 400),
    ({"etag": "*"}, 400),
    ({"c": "no-such-calendar"}, 404),
    ({"c": "task list"}, 404),  # even an event that is stored there
    ({"c": "address book"}, 404),
    ({"i": "t.ics"}, 404),  # a task in a calendar
])
def test_delete_refuses_bad_targets(app, caplog, target, status):
    c, client, home, before = saved_event(app, EVENT)
    client.put_item(home, "t.ics", TODO)
    make_calendar(c, "Chores", "tasks")
    make_calendar(c, "People", "addressbook")
    colls = client.list_collections()
    lst, = [x for x in colls if x.tasks]
    client.put_item(lst, "e.ics", EVENT)
    fields = delete_fields(c, home)
    ids = {"task list": lst.id, "address book": next(x.id for x in colls if x.contacts)}
    bad = {**fields, **{k: ids.get(v, v) for k, v in target.items()}}
    if bad["i"] == "t.ics":
        bad["etag"] = client.get_item_with_etag(home, "t.ics")[1]
    task = client.get_item(home, "t.ics")
    assert c.post("/event/delete", data=bad).status_code == status
    if status == 404:
        assert c.get("/event/delete?" + urlencode(
            {"c": bad["c"], "i": bad["i"]})).status_code == 404
    assert client.get_item(home, "e.ics") == before == client.get_item(lst, "e.ics")
    assert client.get_item(home, "t.ics") == task and delete_audit(caplog) == []
    assert c.post("/event/delete", data=fields).status_code == 302  # the right target


def test_task_list_event_page_has_no_delete_link(app):
    c, client, home = calendar_of(app)
    make_calendar(c, "Chores", "tasks")
    lst, = [x for x in client.list_collections() if x.tasks]
    for coll, offered in ((lst, False), (home, True)):  # the same event in each
        client.put_item(coll, "e.ics", EVENT)
        page = c.get("/event?" + urlencode({"c": coll.id, "i": "e.ics"})).get_data(as_text=True)
        assert "Dentist" in page and (">Delete</a>" in page) is offered


def test_delete_needs_sign_in(app):
    c, client, home, before = saved_event(app, EVENT)
    fields = delete_fields(c, home)
    anonymous = app.test_client()
    r = anonymous.get(delete_url(home))
    assert r.status_code == 302 and r.headers["Location"] == "/"
    with anonymous.session_transaction() as s:
        s["csrf"] = "tok"  # past the CSRF check, still without a user
    assert anonymous.post("/event/delete", data=fields).status_code == 401
    assert client.get_item(home, "e.ics") == before


def test_delete_cannot_reach_another_users_event(open_app, monkeypatch):
    app = open_app  # Radicale would let bob delete alice's items: only the app stops him
    with monkeypatch.context() as m:
        m.setattr("uuid.uuid4", lambda: "alice-only")
        _, alices, private, before = saved_event(app, EVENT)
    bob, bobs, own = calendar_of(app, "bob")
    bobs.put_item(own, "e.ics", EVENT)
    fields = delete_fields(bob, own)
    # The same text, so only the path tells them apart.
    assert fields["etag"] == alices.get_item_with_etag(private, "e.ics")[1]

    for cid, item in (("alice-only", "e.ics"), ("../alice/alice-only", "e.ics"),
                      ("/alice/alice-only/", "e.ics"),
                      (own.id, "../../alice/alice-only/e.ics")):
        assert bob.get("/event/delete?" + urlencode({"c": cid, "i": item})).status_code == 404
        r = bob.post("/event/delete", data={**fields, "c": cid, "i": item})
        assert r.status_code == 404, (cid, item)
    assert alices.get_item(private, "e.ics") == before
    assert bob.post("/event/delete", data=fields).status_code == 302  # his own goes
    assert bobs.events(own, None, None) == []
    assert alices.get_item(private, "e.ics") == before


def test_tasks_view(app):
    c = signed_in(app)
    make_calendar(c, "Chores", "tasks")
    client = dav_for(app)
    lst = client.list_collections()[0]
    client.put_item(lst, "t1.ics", TODO)
    body = c.get("/tasks").data
    assert b"Buy milk" in body and b"1 open" in body


def test_tasks_page_shows_the_next_open_occurrence(app, monkeypatch):
    c = signed_in(app)
    make_calendar(c, "Chores", "tasks")
    client = dav_for(app)
    lst = client.list_collections()[0]
    head = "BEGIN:VTODO\r\nUID:w\r\nDTSTAMP:20260101T000000Z\r\nSUMMARY:Water plants\r\n"
    client.put_item(lst, "w.ics", (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:test\r\n"
        + head + "DTSTART;VALUE=DATE:20990105\r\nDUE;VALUE=DATE:20990105\r\n"
        "RRULE:FREQ=WEEKLY;COUNT=3\r\nEND:VTODO\r\n"
        + head + "RECURRENCE-ID;VALUE=DATE:20990105\r\nSTATUS:COMPLETED\r\nEND:VTODO\r\n"
        "END:VCALENDAR\r\n"))
    slow_todos = DavClient.todos

    def slow_fetch(self, *args):
        time.sleep(1.5)  # Radicale's time doesn't count against the page
        return slow_todos(self, *args)

    with monkeypatch.context() as m:
        m.setattr(DavClient, "todos", slow_fetch)
        m.setattr(calview, "PAGE_SECONDS", 1)
        body = c.get("/tasks").get_data(as_text=True)
    assert "Jan 12, 2099" in body and "Jan 5, 2099" not in body
    assert "1 open" in body and "couldn't be shown" not in body

    # Out of time, the series is listed with its own dates, and the page says so.
    monkeypatch.setattr(calview, "page_deadline", lambda: time.monotonic() - 1)
    body = c.get("/tasks").get_data(as_text=True)
    assert "Jan 5, 2099" in body and "1 open" in body
    assert "1 item couldn't be shown." in body


def test_tasks_view_skips_task_due_beyond_year_9999_locally(app):
    c = signed_in(app)
    assert c.post("/settings/preferences", data={"csrf": "tok", "timezone": "Asia/Tokyo",
                                                 "week_start": "6"}).status_code == 302
    make_calendar(c, "Chores", "tasks")
    client = dav_for(app)
    lst = client.list_collections()[0]
    client.put_item(lst, "t1.ics", TODO)
    client.put_item(lst, "far.ics", TODO.replace("UID:t1", "UID:far").replace(
        "SUMMARY:Buy milk", "SUMMARY:Far away").replace("DUE;VALUE=DATE:20991231", "DUE:99991231T230000Z"))
    r = c.get("/tasks")
    assert r.status_code == 200
    assert b"Buy milk" in r.data and b"Far away" not in r.data and b"1 open" in r.data


# -- completing and reopening tasks ----------------------------------------------

def task_list(app, items, user="alice"):
    """(signed-in client, DavClient, a new task list holding items: name -> text)."""
    c = signed_in(app, user)
    make_calendar(c, "Chores", "tasks")
    client = dav_for(app, user)
    lst = next(x for x in client.list_collections() if x.tasks)
    for name, ics in items.items():
        client.put_item(lst, name, ics)
    return c, client, lst


def task_forms(client):
    """(action, submitted fields, aria-label) of each task form on the tasks page."""
    r = client.get("/tasks")
    assert r.status_code == 200
    forms = []
    for action, inner in re.findall(r'<form method="post" action="(/tasks/\w+)">(.*?)</form>',
                                    r.get_data(as_text=True), re.S):
        fields = re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', inner)
        label = re.search(r'aria-label="([^"]*)"', inner).group(1)
        forms.append((action, {k: html.unescape(v) for k, v in fields}, html.unescape(label)))
    return forms


def task_audit(caplog):
    return [line for line in _audit(caplog) if " action=task-" in line]


def with_props(ics, *lines):
    return ics.replace("END:VTODO", "".join(line + "\r\n" for line in lines) + "END:VTODO")


def prop_values(ics, name):
    return re.findall(rf"^{name}[;:]([^\r\n]*)", ics, re.M)


def test_complete_task_marks_it_done(app, caplog):
    c, client, lst = task_list(app, {"t1.ics": with_props(
        TODO, "STATUS:IN-PROCESS", "PERCENT-COMPLETE:40", "SEQUENCE:4")})
    [(action, fields, label)] = task_forms(c)
    assert (action, label) == ("/tasks/complete", "Complete Buy milk")

    before = datetime.now(timezone.utc).replace(microsecond=0)
    r = c.post(action, data=fields)
    after = datetime.now(timezone.utc)
    assert r.status_code == 302 and r.headers["Location"].endswith("/tasks")

    stored = client.get_item(lst, "t1.ics")
    assert prop_values(stored, "STATUS") == ["COMPLETED"]
    assert prop_values(stored, "PERCENT-COMPLETE") == ["100"]
    assert prop_values(stored, "SEQUENCE") == ["5"]
    for name in ("COMPLETED", "LAST-MODIFIED", "DTSTAMP"):
        [value] = prop_values(stored, name)
        when = datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        assert before <= when <= after, name
    body = c.get("/tasks").get_data(as_text=True)
    assert "Marked done." in body and "0 open" in body and "1 completed" in body
    assert [(a, label) for a, _, label in task_forms(c)] == [("/tasks/reopen", "Reopen Buy milk")]
    assert task_audit(caplog) == [
        f'audit action=task-complete user="alice" collection="{lst.id}" item="t1.ics"']


def test_reopen_task(app, caplog):
    c, client, lst = task_list(app, {"t1.ics": with_props(
        TODO, "STATUS:COMPLETED", "COMPLETED:20260102T030405Z", "PERCENT-COMPLETE:100")})
    [(action, fields, label)] = task_forms(c)
    assert (action, label) == ("/tasks/reopen", "Reopen Buy milk")

    r = c.post(action, data=fields)
    assert r.status_code == 302 and r.headers["Location"].endswith("/tasks")

    stored = client.get_item(lst, "t1.ics")
    assert prop_values(stored, "STATUS") == ["NEEDS-ACTION"]
    assert prop_values(stored, "COMPLETED") == []
    assert prop_values(stored, "PERCENT-COMPLETE") == ["0"]
    assert prop_values(stored, "SEQUENCE") == ["1"]
    assert prop_values(stored, "DTSTAMP") != ["20260101T000000Z"]
    body = c.get("/tasks").get_data(as_text=True)
    assert "Reopened." in body and "1 open" in body and "1 completed" not in body
    assert task_audit(caplog) == [
        f'audit action=task-reopen user="alice" collection="{lst.id}" item="t1.ics"']


def test_complete_task_keeps_unknown_properties_and_alarm(app):
    ics = with_props(
        TODO, 'X-FOO;X-PARAM="a;b:c":kept as it is', "DESCRIPTION:" + "long words " * 20,
        'ATTENDEE;CN="Bob, B.":mailto:bob@example.com', "BEGIN:VALARM", "ACTION:DISPLAY",
        "TRIGGER;RELATED=END:-PT15M", "DESCRIPTION:Reminder", "END:VALARM")
    c, client, lst = task_list(app, {"t1.ics": ics})
    before = client.get_item(lst, "t1.ics")
    [(action, fields, _)] = task_forms(c)
    assert c.post(action, data=fields).status_code == 302
    after = client.get_item(lst, "t1.ics")

    edited = ("STATUS", "COMPLETED", "PERCENT-COMPLETE", "SEQUENCE", "DTSTAMP", "LAST-MODIFIED")

    def others(text):
        return [line for line in text.split("\r\n") if re.split("[;:]", line)[0] not in edited]

    assert others(after) == others(before)
    for kept in ('X-FOO;X-PARAM="a;b:c":', 'ATTENDEE;CN="Bob, B.":', "BEGIN:VALARM",
                 "TRIGGER;RELATED=END:-PT15M"):
        assert kept in after
    assert prop_values(after, "STATUS") == ["COMPLETED"]


@pytest.mark.parametrize("when, extra", [
    ("before the post", ""),
    # The page is out of date, whatever the new version would allow.
    ("before the post", "RRULE:FREQ=YEARLY\r\n"),
    ("between its read and its write", ""),
])
def test_complete_task_changed_on_device_is_409_and_keeps_device_version(app, monkeypatch,
                                                                         caplog, when, extra):
    c, client, lst = task_list(app, {"t1.ics": TODO})
    [(action, fields, _)] = task_forms(c)
    put = DavClient.put_item
    device = TODO.replace("Buy milk", "Buy oat milk").replace("END:VTODO", extra + "END:VTODO")
    if when == "before the post":
        put(client, lst, "t1.ics", device, fields["etag"])
    else:
        read = DavClient.get_item_with_etag

        def device_saves_after_the_read(self, coll, item):
            found = read(self, coll, item)
            monkeypatch.setattr(DavClient, "get_item_with_etag", read)  # only once
            put(client, coll, item, device, found[1])
            return found

        monkeypatch.setattr(DavClient, "get_item_with_etag", device_saves_after_the_read)
    r = c.post(action, data=fields)
    assert r.status_code == 409 and b"Changed on another device" in r.data
    stored = client.get_item(lst, "t1.ics")
    assert "SUMMARY:Buy oat milk" in stored and "STATUS" not in stored
    assert task_audit(caplog) == []


def test_complete_task_deleted_on_device_is_409(app, caplog):
    c, client, lst = task_list(app, {"t1.ics": TODO})
    [(action, fields, _)] = task_forms(c)
    client.delete_item(lst, "t1.ics", fields["etag"])
    r = c.post(action, data=fields)
    assert r.status_code == 409 and b"Changed on another device" in r.data
    assert client.todos(lst) == []
    assert task_audit(caplog) == []


@pytest.mark.parametrize("action, ics", [
    ("/tasks/complete", TODO),
    ("/tasks/reopen", with_props(TODO, "STATUS:COMPLETED")),
])
def test_task_write_cannot_reach_another_users_item(open_app, monkeypatch, action, ics):
    app = open_app  # Radicale would let bob write alice's items: only the app stops him
    # The same collection id, item name and text, so the same ETag, for both.
    with monkeypatch.context() as m:
        m.setattr("uuid.uuid4", lambda: "shared-list")
        _, alices, alice_list = task_list(app, {"t1.ics": ics})
        bob, bobs, bob_list = task_list(app, {"t1.ics": ics}, user="bob")
        m.setattr("uuid.uuid4", lambda: "alice-only")
        make_calendar(signed_in(app), "Private", "tasks")
    assert alice_list.id == bob_list.id == "shared-list"
    private = alices.get_collection("alice-only")
    alices.put_item(private, "t1.ics", ics)
    etag = alices.get_item_with_etag(private, "t1.ics")[1]
    before = [alices.get_item(x, "t1.ics") for x in (alice_list, private)]

    for cid, item in (("alice-only", "t1.ics"), ("../alice/alice-only", "t1.ics"),
                      ("/alice/alice-only/", "t1.ics"),
                      ("shared-list", "../../alice/alice-only/t1.ics"),
                      ("shared-list", "../alice-only/t1.ics")):
        r = bob.post(action, data={"csrf": "tok", "c": cid, "i": item, "etag": etag})
        assert r.status_code == 404, (cid, item)
    assert bobs.get_item_with_etag(bob_list, "t1.ics")[1] == etag  # not changed yet either

    r = bob.post(action, data={"csrf": "tok", "c": "shared-list", "i": "t1.ics", "etag": etag})
    assert r.status_code == 302
    assert bobs.get_item_with_etag(bob_list, "t1.ics")[1] != etag  # only the poster's
    assert [alices.get_item(x, "t1.ics") for x in (alice_list, private)] == before


@pytest.mark.parametrize("target, status", [
    ({"i": "../x"}, 404),
    ({"etag": ""}, 400),
    ({"etag": "*"}, 400),
    ({"c": "no-such-list"}, 404),
    ({"in": "events only"}, 404),  # even a task item that is stored there
    ({"in": "address book", "i": "c1.vcf"}, 404),
    ({"i": "event.ics"}, 404),  # in the task list, but without a VTODO
])
@pytest.mark.parametrize("action", ["/tasks/complete", "/tasks/reopen"])
def test_task_write_refuses_bad_input(app, action, target, status):
    c, client, lst = task_list(app, {"t1.ics": TODO, "event.ics": EVENT})
    make_calendar(c, "Home")
    make_calendar(c, "People", "addressbook")
    colls = client.list_collections()
    home, = [x for x in colls if x.events]
    book, = [x for x in colls if x.contacts]
    client.put_item(home, "t1.ics", TODO)
    client._request("PUT", book.href + "c1.vcf",
                    b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:c1\r\nFN:Carol\r\nN:;Carol;;;\r\n"
                    b"END:VCARD\r\n", content_type="text/vcard; charset=utf-8")
    items = [(lst, "t1.ics"), (lst, "event.ics"), (home, "t1.ics"), (book, "c1.vcf")]
    before = [client.get_item(coll, name) for coll, name in items]

    coll = {"events only": home, "address book": book}.get(target.get("in"), lst)
    item = target.get("i", "t1.ics")
    stored = item if item in ("t1.ics", "event.ics", "c1.vcf") else "t1.ics"
    fields = {"csrf": "tok", "c": coll.id, "i": item,
              "etag": client.get_item_with_etag(coll, stored)[1]}
    fields.update((k, v) for k, v in target.items() if k in ("c", "etag"))
    assert c.post(action, data=fields).status_code == status
    assert [client.get_item(coll, name) for coll, name in items] == before


_OVERRIDE = ("BEGIN:VTODO\r\nUID:t1\r\nDTSTAMP:20260101T000000Z\r\nSUMMARY:Moved\r\n"
             "RECURRENCE-ID;VALUE=DATE:20990105\r\nDUE;VALUE=DATE:20990106\r\nEND:VTODO\r\n")


@pytest.mark.parametrize("ics, status", [
    # A changed occurrence of a task that doesn't repeat, with or without that task.
    (TODO.replace("END:VCALENDAR", _OVERRIDE + "END:VCALENDAR"), 400),
    ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:test\r\n" + _OVERRIDE + "END:VCALENDAR\r\n", 404),
], ids=["override", "override alone"])
def test_task_with_a_changed_occurrence_only_has_no_button(app, ics, status):
    c, client, lst = task_list(app, {"t1.ics": ics})
    assert task_forms(c) == []
    before, etag = client.get_item_with_etag(lst, "t1.ics")
    for action in ("/tasks/complete", "/tasks/reopen"):
        r = c.post(action, data={"csrf": "tok", "c": lst.id, "i": "t1.ics", "etag": etag})
        assert r.status_code == status, action
    assert client.get_item(lst, "t1.ics") == before


def series(*lines, changed=()):
    """A recurring task with these lines, and a changed occurrence for each list
    of lines in ``changed``."""
    todos = "".join(
        "\r\n".join(["BEGIN:VTODO", "UID:w", "DTSTAMP:20260101T000000Z", *own,
                     "END:VTODO", ""])
        for own in [["SUMMARY:Water plants", *lines], *changed])
    return f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:test\r\n{todos}END:VCALENDAR\r\n"


def series_parts(ics):
    """(the series' VTODO, its changed occurrences in the order of their RECURRENCE-ID)."""
    todos = re.findall(r"BEGIN:VTODO\r\n.*?END:VTODO\r\n", ics, re.S)
    [master] = [t for t in todos if not prop_values(t, "RECURRENCE-ID")]
    return master, sorted((t for t in todos if t != master),
                          key=lambda t: prop_values(t, "RECURRENCE-ID")[0].rpartition(":")[2])


def open_due(client):
    """The due date of each open task, as the tasks page shows it."""
    body = client.get("/tasks").get_data(as_text=True).split("<details>")[0]
    return re.findall(r'<span class="due">(?:Overdue \S+ )?\w{3}, (\w{3} \d+, \d{4})', body)


def press(client, label):
    """Send the one task form of the page, which must be a ``label`` button."""
    [(action, fields, shown)] = task_forms(client)
    assert shown == f"{label} Water plants"
    assert client.post(action, data=fields).status_code == 302


def date_lines(todo):
    return sorted(line for line in todo.split("\r\n")
                  if re.split("[;:]", line)[0] in ("RECURRENCE-ID", "DTSTART", "DUE",
                                                   "DURATION", "RRULE", "RDATE"))


_DUBLIN = ";TZID=Europe/Dublin:"
_WEEKLY = "RRULE:FREQ=WEEKLY;COUNT=3"


@pytest.mark.parametrize("lines, before, expected", [
    pytest.param(
        ["DUE;VALUE=DATE:20990105", _WEEKLY], "Jan 5, 2099",
        [(["RECURRENCE-ID;VALUE=DATE:20990105", "DUE;VALUE=DATE:20990105"], "Jan 12, 2099"),
         (["RECURRENCE-ID;VALUE=DATE:20990112", "DUE;VALUE=DATE:20990112"], "Jan 19, 2099")],
        id="all day, DUE only"),
    pytest.param(
        ["DTSTART;VALUE=DATE:20990105", "RDATE;VALUE=DATE:20990112",
         "DUE;VALUE=DATE:20990106"], "Jan 6, 2099",
        [(["RECURRENCE-ID;VALUE=DATE:20990105", "DTSTART;VALUE=DATE:20990105",
           "DUE;VALUE=DATE:20990106"], "Jan 13, 2099")],
        id="RDATE"),
    # Summer time starts on 2026-03-29: the times stay the same on the wall.
    pytest.param(
        [f"DTSTART{_DUBLIN}20260321T090000", f"DUE{_DUBLIN}20260322T170000", _WEEKLY],
        "Mar 22, 2026",
        [([f"RECURRENCE-ID{_DUBLIN}20260321T090000", f"DTSTART{_DUBLIN}20260321T090000",
           f"DUE{_DUBLIN}20260322T170000"], "Mar 29, 2026"),
         ([f"RECURRENCE-ID{_DUBLIN}20260328T090000", f"DTSTART{_DUBLIN}20260328T090000",
           f"DUE{_DUBLIN}20260329T170000"], "Apr 5, 2026")],
        id="time zone across a DST change"),
    # No DUE: the rows show none, and the next one is told by what it writes.
    pytest.param(
        ["DTSTART:20990105T090000Z", "DURATION:P1D", _WEEKLY], None,
        [(["RECURRENCE-ID:20990105T090000Z", "DTSTART:20990105T090000Z", "DURATION:P1D"], None),
         (["RECURRENCE-ID:20990112T090000Z", "DTSTART:20990112T090000Z", "DURATION:P1D"], None)],
        id="DURATION"),
    pytest.param(
        ["DTSTART:20990105T090000Z", "DUE:20990106T170000Z", _WEEKLY], "Jan 6, 2099",
        [(["RECURRENCE-ID:20990105T090000Z", "DTSTART:20990105T090000Z",
           "DUE:20990106T170000Z"], "Jan 13, 2099")],
        id="UTC"),
])
def test_complete_recurring_task_completes_the_shown_occurrence(app, lines, before, expected):
    c, client, lst = task_list(app, {"w.ics": series(*lines)})
    master = series_parts(client.get_item(lst, "w.ics"))[0]
    assert open_due(c) == ([before] if before else [])
    for n, (dates, after) in enumerate(expected):
        press(c, "Complete")
        stored_master, changed = series_parts(client.get_item(lst, "w.ics"))
        assert stored_master == master  # its RRULE as it was, and no STATUS
        assert len(changed) == n + 1
        assert date_lines(changed[n]) == sorted(dates)
        assert prop_values(changed[n], "STATUS") == ["COMPLETED"]
        assert prop_values(changed[n], "PERCENT-COMPLETE") == ["100"]
        assert len(prop_values(changed[n], "COMPLETED")) == 1
        assert open_due(c) == ([after] if after else [])


def test_completed_occurrence_keeps_the_alarm_and_other_properties(app, caplog):
    alarm = ["BEGIN:VALARM", "ACTION:DISPLAY", "TRIGGER;RELATED=END:-PT15M",
             "DESCRIPTION:Reminder", "END:VALARM"]
    kept = ['X-FOO;X-PARAM="a;b:c":kept as it is', "PRIORITY:2", "DESCRIPTION:All of them"]
    c, client, lst = task_list(app, {"w.ics": series(
        "DUE;VALUE=DATE:20990105", _WEEKLY, "SEQUENCE:4", "STATUS:IN-PROCESS",
        "PERCENT-COMPLETE:40", "EXDATE;VALUE=DATE:20990119", "EXRULE:FREQ=YEARLY;COUNT=1",
        *kept, *alarm)})
    master = series_parts(client.get_item(lst, "w.ics"))[0]
    press(c, "Complete")
    stored_master, [done] = series_parts(client.get_item(lst, "w.ics"))
    assert stored_master == master
    for line in ["SUMMARY:Water plants", "UID:w", *kept]:
        assert line + "\r\n" in done, line
    [copied] = re.findall(r"BEGIN:VALARM\r\n.*?END:VALARM", done, re.S)
    assert sorted(copied.split("\r\n")) == sorted(alarm)  # Radicale sorts the lines
    assert prop_values(done, "SEQUENCE") == ["5"]
    assert prop_values(done, "STATUS") == ["COMPLETED"]
    assert prop_values(done, "EXDATE") == []
    assert prop_values(done, "EXRULE") == []
    assert task_audit(caplog) == [
        f'audit action=task-complete user="alice" collection="{lst.id}" item="w.ics"']


def test_complete_recurring_task_edits_the_changed_occurrence(app):
    c, client, lst = task_list(app, {"w.ics": series(
        "DUE;VALUE=DATE:20990105", _WEEKLY, changed=[[
            "RECURRENCE-ID;VALUE=DATE:20990105", "SUMMARY:Water plants",
            "DUE;VALUE=DATE:20990107", "X-MINE:only here"]])})
    master = series_parts(client.get_item(lst, "w.ics"))[0]
    assert open_due(c) == ["Jan 7, 2099"]
    press(c, "Complete")
    stored_master, [done] = series_parts(client.get_item(lst, "w.ics"))  # no second one
    assert stored_master == master
    assert date_lines(done) == ["DUE;VALUE=DATE:20990107", "RECURRENCE-ID;VALUE=DATE:20990105"]
    assert "X-MINE:only here" in done
    assert prop_values(done, "STATUS") == ["COMPLETED"]
    assert open_due(c) == ["Jan 12, 2099"]


def test_last_occurrence_completes_the_series_and_reopen_brings_it_back(app, caplog):
    c, client, lst = task_list(app, {"w.ics": series(
        "DUE;VALUE=DATE:20990105", "RRULE:FREQ=WEEKLY;COUNT=2")})
    press(c, "Complete")
    press(c, "Complete")
    body = c.get("/tasks").get_data(as_text=True)
    assert "0 open" in body and "1 completed" in body

    press(c, "Reopen")
    assert open_due(c) == ["Jan 12, 2099"]
    _, [first, last] = series_parts(client.get_item(lst, "w.ics"))
    assert prop_values(first, "STATUS") == ["COMPLETED"]  # stays done
    assert prop_values(last, "STATUS") == ["NEEDS-ACTION"]
    assert prop_values(last, "COMPLETED") == []
    assert [line.split()[1] for line in task_audit(caplog)] == [
        "action=task-complete", "action=task-complete", "action=task-reopen"]


def test_reopen_completed_series(app):
    c, client, lst = task_list(app, {"w.ics": series(
        "DUE;VALUE=DATE:20990105", _WEEKLY, "STATUS:COMPLETED")})
    press(c, "Reopen")
    master, changed = series_parts(client.get_item(lst, "w.ics"))
    assert changed == [] and prop_values(master, "STATUS") == ["NEEDS-ACTION"]
    assert prop_values(master, "RRULE") == ["FREQ=WEEKLY;COUNT=3"]
    assert open_due(c) == ["Jan 5, 2099"]


def test_complete_recurring_task_twice_from_one_page_is_409(app, caplog):
    c, client, lst = task_list(app, {"w.ics": series("DUE;VALUE=DATE:20990105", _WEEKLY)})
    [(action, fields, _)] = task_forms(c)
    assert c.post(action, data=fields).status_code == 302
    after = client.get_item(lst, "w.ics")
    r = c.post(action, data=fields)
    assert r.status_code == 409 and b"Changed on another device" in r.data
    assert client.get_item(lst, "w.ics") == after
    assert len(task_audit(caplog)) == 1


def test_complete_task_showing_another_occurrence_than_its_form_is_409(app, caplog):
    c, client, lst = task_list(app, {"w.ics": series("DTSTART:20990105T090000Z", _WEEKLY)})
    [(action, fields, _)] = task_forms(c)
    # The same item and ETag, but the form names the time in the zone it was made for.
    assert c.post("/settings/preferences", data={
        "csrf": "tok", "timezone": "Asia/Tokyo", "week_start": "0"}).status_code == 302
    before = client.get_item(lst, "w.ics")
    r = c.post(action, data=fields)
    assert r.status_code == 409 and b"Changed on another device" in r.data
    assert client.get_item(lst, "w.ics") == before
    assert task_audit(caplog) == []


@pytest.mark.parametrize("ics, rows", [
    pytest.param(series("DTSTART:20261102T090000Z", "RRULE:FREQ=MINUTELY",
                        changed=[["RECURRENCE-ID:20261102T090000Z", "STATUS:COMPLETED"]]),
                 1, id="over a limit"),
    pytest.param(series("DUE;VALUE=DATE:20990105", _WEEKLY, changed=[[
        "RECURRENCE-ID;RANGE=THISANDFUTURE;VALUE=DATE:20990112", "SUMMARY:Later"]]),
        1, id="this and future"),
    pytest.param(series("DUE;VALUE=DATE:20990105", _WEEKLY, "STATUS:COMPLETED", changed=[[
        "RECURRENCE-ID;RANGE=THISANDFUTURE;VALUE=DATE:20990112", "SUMMARY:Later"]]),
        1, id="completed, with this and future"),
    # The changed occurrence is open by its own STATUS: only the series' rules it out.
    pytest.param(series("DUE;VALUE=DATE:20990105", _WEEKLY, "STATUS:CANCELLED", changed=[[
        "RECURRENCE-ID;VALUE=DATE:20990105", "DUE;VALUE=DATE:20990105",
        "STATUS:NEEDS-ACTION"]]), 0, id="cancelled"),
    # A change goes to a VTODO directly in the calendar, found by its position:
    # one held by another would shift the positions. FIRST's button would
    # otherwise complete SECOND.
    pytest.param(series(
        "DUE;VALUE=DATE:20990105", _WEEKLY, "BEGIN:VTODO", "UID:w",
        "DTSTAMP:20260101T000000Z", "SUMMARY:Inner", "RECURRENCE-ID;VALUE=DATE:20990119",
        "DUE;VALUE=DATE:20990119", "END:VTODO",
        changed=[["SUMMARY:First", "RECURRENCE-ID;VALUE=DATE:20990105",
                  "DUE;VALUE=DATE:20990105"],
                 ["SUMMARY:Second", "RECURRENCE-ID;VALUE=DATE:20990112",
                  "DUE;VALUE=DATE:20990112"]]), 1, id="nested changed occurrence"),
    pytest.param(series(
        "DUE;VALUE=DATE:20990105", _WEEKLY, "BEGIN:VTODO", "UID:w",
        "DTSTAMP:20260101T000000Z", "SUMMARY:Inner", "RECURRENCE-ID;VALUE=DATE:20990105",
        "DUE;VALUE=DATE:20990105", "END:VTODO"), 1, id="only a nested changed occurrence"),
])
def test_recurring_task_that_cannot_be_changed_has_no_button(app, ics, rows):
    c, client, lst = task_list(app, {"w.ics": ics})
    body = c.get("/tasks").get_data(as_text=True)
    assert body.count('class="what"') == rows
    assert task_forms(c) == []
    before, etag = client.get_item_with_etag(lst, "w.ics")
    for action in ("/tasks/complete", "/tasks/reopen"):
        for rid in ("", "2099-01-05"):
            r = c.post(action, data={"csrf": "tok", "c": lst.id, "i": "w.ics", "etag": etag,
                                     "rid": rid})
            assert r.status_code == 400 and b"This repeating task" in r.data, (action, rid)
    assert client.get_item(lst, "w.ics") == before


def test_open_occurrence_cannot_be_reopened(app):
    c, client, lst = task_list(app, {"w.ics": series("DUE;VALUE=DATE:20990105", _WEEKLY)})
    [(_, fields, _)] = task_forms(c)
    before = client.get_item(lst, "w.ics")
    assert c.post("/tasks/reopen", data=fields).status_code == 400
    assert client.get_item(lst, "w.ics") == before


def test_recurring_task_is_not_changed_when_out_of_time(app, monkeypatch):
    c, client, lst = task_list(app, {"w.ics": series("DUE;VALUE=DATE:20990105", _WEEKLY)})
    [(action, fields, _)] = task_forms(c)
    before = client.get_item(lst, "w.ics")
    monkeypatch.setattr(calview, "page_deadline", lambda: time.monotonic() - 1)
    assert c.post(action, data=fields).status_code == 400
    assert client.get_item(lst, "w.ics") == before


def test_task_holding_another_task_has_no_button(app):
    # The buttons on both rows would change the outer task.
    nested = with_props(TODO, "BEGIN:VTODO", "UID:t1", "DTSTAMP:20260101T000000Z",
                        "SUMMARY:in", "END:VTODO")
    c, _, _ = task_list(app, {"t1.ics": nested})
    assert "2 open" in c.get("/tasks").get_data(as_text=True)
    assert task_forms(c) == []


@pytest.mark.parametrize("etag", [None, "", 'W/"1"', "0" * 64],
                         ids=["none", "empty", "weak", "unquoted"])
def test_task_without_a_usable_etag_has_no_button(app, monkeypatch, etag):
    other = TODO.replace("UID:t1", "UID:t2").replace("Buy milk", "Buy eggs")
    c, _, _ = task_list(app, {"t1.ics": TODO, "t2.ics": other})
    read = DavClient._multistatus

    def answer(text):
        for href, props in read(text):
            if href.endswith("/t1.ics"):
                if etag is None:
                    del props["{DAV:}getetag"]
                else:
                    props["{DAV:}getetag"].text = etag
            yield href, props

    monkeypatch.setattr(DavClient, "_multistatus", staticmethod(answer))
    assert "2 open" in c.get("/tasks").get_data(as_text=True)
    assert [label for _, _, label in task_forms(c)] == ["Complete Buy eggs"]


def test_preferences_change_display(app):
    c = signed_in(app)
    r = c.post("/settings/preferences", data={"csrf": "tok", "timezone": "Europe/Berlin",
                                              "week_start": "0", "clock": "24"})
    assert r.status_code == 302
    s = app.test_store.get_settings("alice")
    assert s.timezone == "Europe/Berlin" and s.week_start == 0 and s.clock24
    body = c.get("/calendar?month=2026-11").data
    assert re.search(rb"<th[^>]*>Mon</th>", body)
    assert c.post("/settings/preferences", data={"csrf": "tok", "timezone": "Mars/Base",
                                                 "week_start": "0"}).status_code == 400


def test_week_can_start_on_saturday(app):
    c = signed_in(app)
    r = c.post("/settings/preferences", data={"csrf": "tok", "timezone": "Europe/Berlin",
                                              "week_start": "5"})
    assert r.status_code == 302
    # November 2026 begins on a Sunday, so the grid begins the day before.
    body = c.get("/calendar?month=2026-11").get_data(as_text=True)
    assert re.findall(r"<th[^>]*>(\w+)</th>", body) == [
        "Sat", "Sun", "Mon", "Tue", "Wed", "Thu", "Fri"]
    first = re.search(r'class="daynum" href="[^"]*start=([\d-]+)"', body).group(1)
    assert first == "2026-10-31" and date.fromisoformat(first).weekday() == 5
    assert '<option value="5" selected>Saturday</option>' in c.get("/settings").get_data(as_text=True)
    assert c.post("/settings/preferences", data={"csrf": "tok", "timezone": "Europe/Berlin",
                                                 "week_start": "3"}).status_code == 400
    assert app.test_store.get_settings("alice").week_start == 5


def test_radicale_down_shows_friendly_error(app):
    app.config["RADICALE_INTERNAL_URL"] = "http://127.0.0.1:1"
    r = signed_in(app).get("/calendar")
    assert r.status_code == 502 and b"Calendar server unavailable" in r.data


def test_event_for_a_missing_item_is_404_not_502(app):
    c = signed_in(app)
    make_calendar(c, "Mine")
    mine = dav_for(app, "alice").list_collections()[0]
    r = c.get("/event", query_string={"c": mine.id, "i": "missing.ics"})
    assert r.status_code == 404 and b"Not found" in r.data


def test_event_other_radicale_failure_is_still_502(app, monkeypatch):
    c = signed_in(app)
    make_calendar(c, "Mine")
    mine = dav_for(app, "alice").list_collections()[0]

    class Resp:
        status_code = 500
        text = ""

    real = requests.Session.request

    def request(self, method, *a, **k):
        return Resp() if method == "GET" else real(self, method, *a, **k)

    monkeypatch.setattr(requests.Session, "request", request)
    r = c.get("/event", query_string={"c": mine.id, "i": "x.ics"})
    assert r.status_code == 502 and b"Calendar server unavailable" in r.data


def test_export_of_a_calendar_deleted_meanwhile_is_404_not_a_file(app, monkeypatch, caplog):
    c = signed_in(app)
    make_calendar(c, "Mine")
    mine = dav_for(app, "alice").list_collections()[0]
    real = requests.Session.request

    def request(self, method, url, **kwargs):
        if method == "GET":  # a phone deletes it between the lookup and the GET
            assert real(self, "DELETE", url, timeout=10).status_code == 200
        return real(self, method, url, **kwargs)

    monkeypatch.setattr(requests.Session, "request", request)
    r = c.get(f"/settings/collections/{mine.id}/export")
    assert r.status_code == 404 and b"Calendar server unavailable" not in r.data
    assert "Content-Disposition" not in r.headers
    assert "calendar server error" not in caplog.text
    assert dav_for(app, "alice").list_collections() == []


def test_export_radicale_failure_is_502_not_a_file(app, monkeypatch):
    c = signed_in(app)
    make_calendar(c, "Mine")
    mine = dav_for(app, "alice").list_collections()[0]

    class Resp:
        status_code = 500
        content = b"server says no"

    real = requests.Session.request

    def request(self, method, *a, **k):
        return Resp() if method == "GET" else real(self, method, *a, **k)

    monkeypatch.setattr(requests.Session, "request", request)
    r = c.get(f"/settings/collections/{mine.id}/export")
    assert r.status_code == 502 and b"Calendar server unavailable" in r.data
    assert "Content-Disposition" not in r.headers and b"server says no" not in r.data


def test_import_makes_a_new_collection_of_each_kind(app):
    c = signed_in(app)
    make_calendar(c, "Home")
    home = dav_for(app).list_collections()[0]
    dav_for(app).put_item(home, "e1.ics", EVENT)
    make_calendar(signed_in(app, "bob"), "Bob's")
    home_before = dav_for(app).export_collection(home)
    bob_before = _snapshot(app, "bob")

    for data, name, filename in (
            (ics_file(vevent("a"), vevent("b")), "Holidays", "h.ics"),
            (ics_file(vtodo("t")), "Chores", "t.ics"),
            (ics_file(vevent("m"), vtodo("n")), "Mixed", "m.ics"),
            (vcard("p") + vcard("q"), "People", "p.vcf")):
        r = import_file(c, data, name, filename)
        assert r.status_code == 302 and r.headers["Location"] == "/settings", name
        assert f"Imported \u201c{name}\u201d.".encode() in c.get("/settings").data

    client = dav_for(app)
    colls = {x.name: x for x in client.list_collections()}
    assert set(colls) == {"Home", "Holidays", "Chores", "Mixed", "People"}
    assert {name: (x.kind_label, x.color) for name, x in colls.items() if name != "People"} == {
        "Home": ("Calendar", "#ff0000"), "Holidays": ("Calendar", "#00ff00"),
        "Chores": ("Task list", "#00ff00"), "Mixed": ("Calendar + tasks", "#00ff00")}
    assert colls["People"].kind_label == "Address book"
    for name, held in (("Holidays", [b"SUMMARY:Event a", b"SUMMARY:Event b"]),
                       ("Chores", [b"SUMMARY:Task t"]),
                       ("Mixed", [b"SUMMARY:Event m", b"SUMMARY:Task n"]),
                       ("People", [b"FN:Person p", b"FN:Person q"])):
        data = client.export_collection(colls[name])
        for text in held:
            assert text in data, (name, text)
    # Nothing that was there before has changed, and nothing went to anyone else.
    assert client.export_collection(colls["Home"]) == home_before
    assert _snapshot(app, "bob") == bob_before


@pytest.mark.parametrize("kind, data, held", [
    ("calendar", ics_file(vevent("a"), vevent("b")), [b"SUMMARY:Event a", b"SUMMARY:Event b"]),
    ("tasks", ics_file(vtodo("a"), vtodo("b")), [b"SUMMARY:Task a", b"SUMMARY:Task b"]),
    ("addressbook", vcard("a") + vcard("b"), [b"FN:Person a", b"FN:Person b"]),
])
def test_exported_file_imports_again(app, kind, data, held):
    c = signed_in(app)
    assert import_file(c, data, "First").status_code == 302
    [first] = dav_for(app).list_collections()
    exported = c.get(f"/settings/collections/{first.id}/export").data
    assert import_file(c, exported, "Second").status_code == 302
    client = dav_for(app)
    second = next(x for x in client.list_collections() if x.name == "Second")
    assert (second.events, second.tasks, second.contacts) == (
        kind == "calendar", kind == "tasks", kind == "addressbook")
    again = client.export_collection(second)
    for text in held:
        assert text in again, text


def test_import_accepts_a_byte_order_mark(app):
    c = signed_in(app)
    r = import_file(c, codecs.BOM_UTF8 + ics_file(vevent("a")).encode())
    assert r.status_code == 302
    [coll] = dav_for(app).list_collections()
    assert b"SUMMARY:Event a" in dav_for(app).export_collection(coll)


def _file_of(size):
    """An .ics file of one event that is ``size`` bytes long."""
    # One long line: vobject, which Radicale parses with, is slow on a folded one.
    head, tail = ics_file(vevent("big", "DESCRIPTION:@\r\n")).split("@")
    data = (head + "x" * (size - len(head) - len(tail)) + tail).encode()
    assert len(data) == size
    return data


def test_import_takes_a_larger_body_than_other_routes(app):
    c = signed_in(app)
    data = _file_of(1024 * 1024)
    r = c.post("/settings/collections", data={"csrf": "tok", "kind": "calendar", "name": "Work",
                                             "file": (io.BytesIO(data), "a.ics")})
    assert r.status_code == 413 and b"too large to send, so nothing was saved" in r.data
    assert dav_for(app).list_collections() == []
    assert import_file(c, data).status_code == 302
    assert [x.name for x in dav_for(app).list_collections()] == ["Imported"]


def test_import_file_size_limit(app):
    c = signed_in(app)
    assert web.MAX_IMPORT_BYTES == 2 * 1024 * 1024
    # One byte over is refused by the route, a body over its limit before that.
    for size in (web.MAX_IMPORT_BYTES + 1, web.MAX_IMPORT_BODY):
        r = import_file(c, _file_of(size))
        assert r.status_code == 413, size
        assert b"That file is larger than 2 MiB, so nothing was imported." in r.data
        assert dav_for(app).list_collections() == []
    assert import_file(c, _file_of(web.MAX_IMPORT_BYTES)).status_code == 302
    assert len(dav_for(app).list_collections()) == 1


def test_import_takes_no_more_than_the_entry_limit(app, monkeypatch):
    monkeypatch.setattr(web, "MAX_IMPORT_ENTRIES", 3)
    c = signed_in(app)
    assert import_file(c, "".join(map(vcard, "abcd"))).status_code == 400
    assert dav_for(app).list_collections() == []
    assert import_file(c, "".join(map(vcard, "abc"))).status_code == 302
    assert len(dav_for(app).list_collections()) == 1


_MANY = 2001  # one more than the limit

_REFUSED_IMPORTS = {
    "empty": (b"", "isn&#39;t an .ics or .vcf file"),
    "blank lines": (b"\r\n\r\n", "isn&#39;t an .ics or .vcf file"),
    "not a calendar": (b"<html>hello</html>", "isn&#39;t an .ics or .vcf file"),
    "latin-1": (ics_file(vevent("a")).encode().replace(b"Event", b"Ev\xe9nt"), "isn&#39;t UTF-8 text"),
    "no entries": (ics_file(), "no events, tasks or contacts"),
    "journal only": (ics_file("BEGIN:VJOURNAL\r\nUID:j\r\nEND:VJOURNAL\r\n"),
                     "no events, tasks or contacts"),
    "contact in a calendar": (ics_file(vcard("a")), "no events, tasks or contacts"),
    "event among contacts": (vcard("a") + vevent("b"), "server could not read that file"),
    "truncated": (ics_file(vevent("a"))[:-30], "server could not read that file"),
    "one bad entry": (ics_file(vevent("a"), vevent("b", "DTEND:notadate\r\n")),
                      "server could not read that file"),
    "truncated contacts": (vcard("a") + vcard("b")[:-12], "server could not read that file"),
    "events": (ics_file(*[vevent(str(i)) for i in range(_MANY)]), "more than 2000 entries"),
    "journals": (ics_file(vevent("a"), "BEGIN:VJOURNAL\r\nEND:VJOURNAL\r\n" * 2000),
                 "more than 2000 entries"),
    "contacts": ("BEGIN:VCARD\r\nEND:VCARD\r\n" * _MANY, "more than 2000 entries"),
}


@pytest.mark.parametrize("case", list(_REFUSED_IMPORTS))
def test_refused_import_creates_nothing(app, case):
    data, message = _REFUSED_IMPORTS[case]
    c = signed_in(app)
    make_calendar(c, "Home")
    before = _snapshot(app, "alice")
    r = import_file(c, data)
    assert r.status_code == 400 and message.encode() in r.data
    assert _snapshot(app, "alice") == before
    assert not web._IMPORT_LOCK.locked()


def _card(uid, begin="BEGIN:VCARD", end="END:VCARD", inside=""):
    return (f"{begin}\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:Person {uid}\r\nN:P;;;;\r\n{inside}"
            f"{end}\r\n" if end else
            f"{begin}\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:Person {uid}\r\nN:P;;;;\r\n{inside}")


def _cards(begin="BEGIN:VCARD", end="END:VCARD", inside=""):
    """One card as usual, then three spelled as given."""
    return vcard("a") + "".join(_card(uid, begin, end, inside) for uid in "bcd")


_QP = 'ENCODING=QUOTED-PRINTABLE;X="=\r\n"'  # a parameter that goes on to the next line

# Each is four entries to Radicale, however it is spelled, with at least one of the vobject
# releases it may parse with: they disagree about PROFILE and about what a blank line is.
_SPELLED_ENTRIES = {
    "lower case": _cards("begin:vcard", "end:vcard"),
    "folded": _cards("BEG\r\n IN:VC\r\n\tARD", "EN\r\n D:VC\r\n\tARD"),
    "folded over an empty line": _cards("BEGIN:VC\r\n\r\n ARD", "END:VC\r\n\r\n ARD"),
    "control character": _cards("BEG\x00IN:VCARD", "E\x00ND:VCARD"),
    "group and parameter": _cards("a.BEGIN;X=1:VCARD", "a.END;X=1:VCARD"),
    "indented after a blank line": _cards("\u00a0\r\n BEGIN:VCARD", "\u00a0\r\n END:VCARD"),
    "PROFILE": _cards("PROFILE:VCARD"),
    "PROFILE, the last without END": vcard("a") + _card("b", "PROFILE:VCARD")
        + _card("c", "PROFILE:VCARD") + _card("d", "PROFILE:VCARD", end=""),
    "PROFILE, the last ending inside": vcard("a") + _card("b", "PROFILE:VCARD")
        + _card("c", "PROFILE:VCARD")
        + _card("d", "PROFILE:VCARD", end="", inside="BEGIN:VALARM\r\nEND:VALARM\r\n"),
    # U+FB06 is a ligature that upper-cases to "ST".
    "ligature": vcard("a") + "".join(
        f"BEGIN:VLI\ufb06\r\nUID:{uid}\r\nEND:VLI\ufb06\r\n" for uid in "bcd"),
    "quoted-printable": _cards(f"BEGIN;{_QP}:VCARD", f"END;{_QP}:VCARD"),
    # "quoted-printable" is a valid group, and a line that says it and ends in "=" goes on.
    "quoted-printable in the name": _cards("quoted-printable.BEG=\r\nIN:VCARD",
                                           "quoted-printable.EN=\r\nD:VCARD"),
    "folded over a line with a stray CR": _cards("BEG\r\n \r\r\n IN:VCARD",
                                                 "EN\r\n \r\r\n D:VCARD"),
    "encoded value": _cards("BEGIN;QUOTED-PRINTABLE:=56CARD", "END;QUOTED-PRINTABLE:=56CARD"),
    # Radicale takes the space out of "END :" after a TZID= line.
    "space before the colon": _cards(end="END :VCARD", inside="NOTE:n\r\n TZID=\r\n"),
}


@pytest.mark.parametrize("case", list(_SPELLED_ENTRIES))
def test_no_spelling_of_an_entry_escapes_the_limit(app, monkeypatch, case):
    monkeypatch.setattr(web, "MAX_IMPORT_ENTRIES", 3)
    c = signed_in(app)
    r = import_file(c, _SPELLED_ENTRIES[case])
    assert r.status_code == 400 and b"more than 3 entries" in r.data
    assert dav_for(app).list_collections() == []


@pytest.mark.parametrize("case", list(_SPELLED_ENTRIES))
def test_a_spelled_entry_counts_once(app, monkeypatch, case):
    data = _SPELLED_ENTRIES[case]
    try:
        radicale.item.read_components(data)
    except Exception:
        pytest.skip("this vobject release refuses the spelling")
    monkeypatch.setattr(web, "MAX_IMPORT_ENTRIES", 4)
    c = signed_in(app)
    assert import_file(c, data).status_code == 302
    [coll] = dav_for(app).list_collections()
    # By UID: what PROFILE opened is stored without BEGIN and END lines.
    assert dav_for(app).export_collection(coll).count(b"\nUID:") == 4


def test_components_that_are_not_entries_do_not_count(app, monkeypatch):
    monkeypatch.setattr(web, "MAX_IMPORT_ENTRIES", 3)
    c = signed_in(app)
    zone = ("BEGIN:VTIMEZONE\r\nTZID:Test\r\n"
            + "".join(f"BEGIN:{kind}\r\nDTSTART:19700101T000000\r\nTZOFFSETFROM:+0000\r\n"
                      f"TZOFFSETTO:+0000\r\nEND:{kind}\r\n" for kind in ("STANDARD", "DAYLIGHT"))
            + "END:VTIMEZONE\r\n")
    alarm = "BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:a\r\nTRIGGER:-PT5M\r\nEND:VALARM\r\n"
    assert import_file(c, ics_file(zone, *[vevent(uid, alarm) for uid in "abc"])).status_code == 302
    # A card may name its profile inside BEGIN and END too.
    cards = "".join(_card(uid, inside="PROFILE:VCARD\r\n") for uid in "abc")
    assert import_file(c, cards + "\r\n\r\n").status_code == 302
    assert len(dav_for(app).list_collections()) == 2


@pytest.mark.parametrize("form, message", [
    ({}, "Choose a file to import."),
    ({"file": (io.BytesIO(b""), "")}, "Choose a file to import."),
    ({"file": "BEGIN:VCARD"}, "Choose a file to import."),
    ({"name": " "}, "Name must be"),
])
def test_import_needs_a_file_and_a_name(app, form, message):
    c = signed_in(app)
    r = c.post("/settings/import", content_type="multipart/form-data",
               data={"csrf": "tok", "name": "Imported", **form})
    assert r.status_code == 400 and message.encode() in r.data
    assert dav_for(app).list_collections() == []


def test_import_shows_a_hostile_name_escaped_and_ignores_the_filename(app):
    c = signed_in(app)
    name = '<script>alert(1)</script> "x" &'
    r = import_file(c, ics_file(vevent("a")), name, "../../<img src=x>evil.ics")
    assert r.status_code == 302
    [coll] = dav_for(app).list_collections()
    assert coll.name == name and re.fullmatch(r"[0-9a-f-]{36}", coll.id)
    page = c.get("/settings").data
    assert html.escape(name).replace("&quot;", "&#34;").encode() in page
    assert b"alert(1)</script>" not in page
    assert b"evil.ics" not in page and b"<img src=x>" not in page


def test_one_import_runs_at_a_time(app, monkeypatch):
    c = signed_in(app)
    with web._IMPORT_LOCK, monkeypatch.context() as m:
        # Radicale would keep any request waiting while the other one is stored.
        m.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("asked Radicale"))
        r = import_file(c, ics_file(vevent("a")))
        assert r.status_code == 503
        assert b"Another import is running. Try again in a few minutes." in r.data
    assert dav_for(app).list_collections() == []
    assert import_file(c, ics_file(vevent("a"))).status_code == 302
    assert len(dav_for(app).list_collections()) == 1
    assert not web._IMPORT_LOCK.locked()


def test_import_holds_the_lock_while_radicale_writes(app, monkeypatch):
    c = signed_in(app)
    seen = []
    real = requests.Session.request

    def request(self, method, url, **kwargs):
        if method in ("PUT", "PROPPATCH"):
            seen.append((method, kwargs["timeout"], web._IMPORT_LOCK.locked()))
        return real(self, method, url, **kwargs)

    monkeypatch.setattr(requests.Session, "request", request)
    assert import_file(c, ics_file(vevent("a"))).status_code == 302
    # The PROPPATCH may have to wait for another import, so it gets the same time.
    assert seen == [("PUT", 120, True), ("PROPPATCH", 120, True)]
    assert not web._IMPORT_LOCK.locked()


def _failing(monkeypatch, failures):
    """Make the DAV requests named in ``failures`` time out or answer 500.

    Returns the list that records each request's method and timeout.
    """
    real = requests.Session.request
    seen = []

    def request(self, method, url, **kwargs):
        seen.append((method, kwargs["timeout"]))
        if failures.get(method) == "timeout":
            raise requests.ReadTimeout()
        if method in failures:
            return SimpleNamespace(status_code=failures[method])
        return real(self, method, url, **kwargs)

    monkeypatch.setattr(requests.Session, "request", request)
    return seen


@pytest.mark.parametrize("failure", [500, "timeout"])
def test_import_whose_properties_fail_leaves_nothing(app, monkeypatch, caplog, failure):
    c = signed_in(app)
    with monkeypatch.context() as m:
        seen = _failing(m, {"PROPPATCH": failure})
        r = import_file(c, ics_file(vevent("a")))
    assert r.status_code == 502 and b"Calendar server unavailable" in r.data
    # The DELETE may have to wait for another import, like the calls before it.
    assert seen == [("PUT", 120), ("PROPPATCH", 120), ("DELETE", 120)]
    assert dav_for(app).list_collections() == []
    assert not web._IMPORT_LOCK.locked()
    assert _audit(caplog) == []


@pytest.mark.parametrize("proppatch, delete", [
    ("timeout", "timeout"), (500, "timeout"), ("timeout", 500), (500, 500),
])
def test_import_that_cannot_be_removed_again_says_to_check(app, monkeypatch, caplog,
                                                           proppatch, delete):
    c = signed_in(app)
    with monkeypatch.context() as m:
        _failing(m, {"PROPPATCH": proppatch, "DELETE": delete})
        r = import_file(c, ics_file(vevent("a")))
    assert r.status_code == 502
    assert b"Check the list in Settings in a few minutes before you try again" in r.data
    assert b"The new one may be there without the name and color you chose." in r.data
    assert b"Try again in a moment" not in r.data
    # It is there, under the name the file gives.
    assert [x.name for x in dav_for(app).list_collections()] == ["From the file"]
    said = {500: r"{} /alice/[0-9a-f-]{{36}}/ failed: HTTP 500",
            "timeout": "cannot reach calendar server: ReadTimeout"}
    [error] = [x.getMessage() for x in caplog.records if x.levelname == "ERROR"]
    assert re.fullmatch(f"calendar server error: {said[proppatch].format('PROPPATCH')}; removing "
                        f"the new collection failed: {said[delete].format('DELETE')}", error), error
    assert not web._IMPORT_LOCK.locked()
    assert _audit(caplog) == []


@pytest.mark.parametrize("status, expected, message", [
    (400, 400, "server could not read that file"),
    (403, 400, "server could not read that file"),
    (409, 400, "server could not read that file"),
    (415, 400, "server could not read that file"),
    (412, 400, "larger than the calendar server accepts"),
    (413, 400, "larger than the calendar server accepts"),
    (500, 502, "Calendar server unavailable"),
])
def test_import_that_radicale_refuses(app, monkeypatch, status, expected, message):
    c = signed_in(app)

    def request(self, method, url, **kwargs):
        assert method == "PUT", method  # nothing else is asked for a refused file
        return SimpleNamespace(status_code=status)

    monkeypatch.setattr(requests.Session, "request", request)
    r = import_file(c, ics_file(vevent("a")))
    assert r.status_code == expected and message.encode() in r.data
    assert not web._IMPORT_LOCK.locked()


def test_import_of_an_entry_over_radicales_size_limit(small_item_radicale_server):
    app = _app_for(small_item_radicale_server)
    c = signed_in(app)
    r = import_file(c, ics_file(vevent("a"), vevent("b", f"DESCRIPTION:{'x' * 6000}\r\n")))
    assert r.status_code == 400 and b"larger than the calendar server accepts" in r.data
    assert dav_for(app).list_collections() == []


@pytest.mark.parametrize("error, expected, message", [
    (requests.ReadTimeout, 504, "may still be loading it"),
    (requests.ConnectTimeout, 502, "Calendar server unavailable"),  # it never got the file
])
def test_import_that_radicale_does_not_answer(app, monkeypatch, caplog, error, expected, message):
    c = signed_in(app)

    def request(self, method, url, **kwargs):
        assert method == "PUT", method
        raise error()

    monkeypatch.setattr(requests.Session, "request", request)
    r = import_file(c, ics_file(vevent("a")))
    assert r.status_code == expected and message.encode() in r.data
    assert "calendar server error" in caplog.text
    assert _audit(caplog) == []
    assert not web._IMPORT_LOCK.locked()


def test_dav_error_log_is_escaped_and_bounded(app, monkeypatch, caplog):
    def boom(self):
        raise DavError("bad href /alice/a\nFAKE\x1b[2J" + "x" * 5000)
    monkeypatch.setattr(DavClient, "list_collections", boom)
    r = signed_in(app).get("/calendar")
    assert r.status_code == 502
    [msg] = [x.getMessage() for x in caplog.records if "calendar server error" in x.getMessage()]
    assert "/alice/a\\x0aFAKE\\x1b[2J" in msg
    assert "\n" not in msg and "\x1b" not in msg and len(msg) < 400


# -- app passwords ------------------------------------------------------------------

def test_create_password_shown_once_and_works_in_radicale(app):
    import requests
    c = signed_in(app)
    r = c.post("/settings/app-passwords", data={"label": "Pixel", "csrf": "tok"})
    pw = re.search(rb'class="secret">([a-z0-9-]+)<', r.data).group(1).decode()
    assert pw.encode() not in c.get("/settings").data
    status = requests.request("PROPFIND", app.radicale["url"] + "/alice/", auth=("alice", pw),
                              headers={"Depth": "0"}, timeout=10).status_code
    assert status == 207


def test_cannot_revoke_other_users_password(app):
    entry, pw = app.test_store.create("bob", "Phone")
    signed_in(app, "alice").post(f"/settings/app-passwords/{entry.id}/revoke", data={"csrf": "tok"})
    assert app.test_store.verify("bob", pw)


def _propfind_status(app, password, user="alice"):
    return requests.request("PROPFIND", f"{app.radicale['url']}/{user}/", auth=(user, password),
                            headers={"Depth": "0"}, timeout=10).status_code


def test_revoke_confirmation_page_shows_device(app):
    c = signed_in(app)
    entry, _ = app.test_store.create("alice", "Pixel 9")
    db = sqlite3.connect(app.radicale["db"])
    with db:
        db.execute("UPDATE app_passwords SET created_at = ?, last_used_at = ? WHERE id = ?",
                   (int(datetime.fromisoformat("2026-03-01T15:30:00+00:00").timestamp()),
                    int(datetime.fromisoformat("2026-04-02T19:05:00+00:00").timestamp()),
                    entry.id))
    db.close()
    url = f"/settings/app-passwords/{entry.id}/revoke"
    r = c.get(url)
    assert r.status_code == 200
    page = r.get_data(as_text=True)
    assert "Revoke \u201cPixel 9\u201d?" in page
    # In the user's time zone, which is the server default here.
    assert "<dt>Created</dt><dd>Sun, Mar 1, 2026 10:30am</dd>" in page
    assert "<dt>Last synced</dt><dd>Thu, Apr 2, 2026 3:05pm</dd>" in page
    assert "<p>The device using this password will stop syncing. This can't be undone.</p>" in page
    assert f'<form method="post" action="{url}"' in page
    # Look inside this form only: the sign-out form has an identical token field.
    form = page.split(f'<form method="post" action="{url}"', 1)[1].split("</form>", 1)[0]
    assert '<input type="hidden" name="csrf" value="tok">' in form
    assert '<a href="/settings#devices">Cancel</a>' in page


def test_get_revoke_page_revokes_nothing(app):
    c = signed_in(app)
    entry, password = app.test_store.create("alice", "Phone")
    url = f"/settings/app-passwords/{entry.id}/revoke"
    assert c.get(url).status_code == 200
    assert app.test_store.list("alice", include_revoked=True) == [entry]
    assert _propfind_status(app, password) == 207
    # The page's form posts to the same address, and that does revoke.
    assert c.post(url, data={"csrf": "tok"}).status_code == 302
    assert app.test_store.list("alice") == []
    assert _propfind_status(app, password) == 401


def test_revoke_confirmation_is_404_for_other_users_entry(app):
    entry, password = app.test_store.create("alice", "Alice phone")
    url = f"/settings/app-passwords/{entry.id}/revoke"
    r = signed_in(app, "bob").get(url)
    assert r.status_code == 404 and b"Alice phone" not in r.data
    assert app.test_store.list("alice", include_revoked=True) == [entry]
    assert app.test_store.verify("alice", password)
    r = app.test_client().get(url)
    assert r.status_code == 302 and r.headers["Location"] == "/"

    alice = signed_in(app)
    assert alice.get(url).status_code == 200
    assert alice.get("/settings/app-passwords/nosuchid/revoke").status_code == 404
    app.test_store.revoke(entry.id)
    assert alice.get(url).status_code == 404


def test_revoke_confirmation_escapes_label(app):
    entry, _ = app.test_store.create("alice", "<img src=x>")
    r = signed_in(app).get(f"/settings/app-passwords/{entry.id}/revoke")
    assert r.status_code == 200
    assert b"<img" not in r.data
    assert "Revoke \u201c&lt;img src=x&gt;\u201d?" in r.get_data(as_text=True)


def test_settings_links_to_revoke_confirmation(app):
    c = signed_in(app)
    entry, _ = app.test_store.create("alice", "Phone")
    page = c.get("/settings").get_data(as_text=True)
    url = f"/settings/app-passwords/{entry.id}/revoke"
    assert f'<a class="danger" href="{url}">Revoke</a>' in page
    assert f'action="{url}"' not in page


def _create_read_only(c, label="Display"):
    return c.post("/settings/app-passwords",
                  data={"csrf": "tok", "label": label, "read_only": "1"})


def _shown_password(r):
    return re.search(rb'class="secret">([a-z0-9-]+)<', r.data).group(1).decode()


@pytest.mark.usefixtures("groups_support")
def test_read_only_password_from_settings_cannot_write(app, caplog):
    c = signed_in(app)
    r = _create_read_only(c)  # before the user's first request to Radicale
    assert r.status_code == 200
    assert "<dt>Access</dt><dd>Read-only: the device can't change anything</dd>" in (
        r.get_data(as_text=True))
    password = _shown_password(r)
    [entry] = app.test_store.list("alice")
    assert entry.read_only and entry.last_used_at is None  # the page's own check is no sync
    assert _audit(caplog) == [
        f'audit action=app-password-create user="alice" id="{entry.id}" label="Display"'
        ' expires_days="never"']
    make_calendar(c)
    [coll] = dav_for(app).list_collections()
    put = requests.put(f"{app.radicale['url']}{coll.href}a.ics", auth=("alice", password),
                       data=EVENT, headers={"Content-Type": "text/calendar"}, timeout=10)
    assert put.status_code == 403
    assert dav_for(app).events(coll, datetime(2000, 1, 1, tzinfo=ZoneInfo("UTC")),
                               datetime(2100, 1, 1, tzinfo=ZoneInfo("UTC"))) == []
    assert _propfind_status(app, password) == 207


def test_read_only_password_is_marked_on_the_settings_pages(app):
    c = signed_in(app)
    ro, _ = app.test_store.create("alice", "Display", read_only=True)
    full, _ = app.test_store.create("alice", "Phone")
    page = c.get("/settings").get_data(as_text=True)
    assert ('<input type="checkbox" name="read_only" value="1"> Read-only '
            "(the device can't change anything)</label>" in page)
    assert '<td>Display <span class="badge">Read-only</span></td>' in page
    assert "<td>Phone</td>" in page
    confirm = c.get(f"/settings/app-passwords/{ro.id}/revoke").get_data(as_text=True)
    assert "<dt>Access</dt><dd>Read-only</dd>" in confirm
    confirm = c.get(f"/settings/app-passwords/{full.id}/revoke").get_data(as_text=True)
    assert "Read-only" not in confirm


def test_password_without_the_read_only_box_can_write(app):
    r = signed_in(app).post("/settings/app-passwords", data={"csrf": "tok", "label": "Phone"})
    assert "Read-only" not in r.get_data(as_text=True).split("<dl", 1)[1].split("</dl>", 1)[0]
    [entry] = app.test_store.list("alice")
    assert app.test_store.access("alice", _shown_password(r)) == (entry.id, False)


def _assert_no_read_only_password(app, r, caplog):
    page = r.get_data(as_text=True)
    assert r.status_code == 502
    assert "confirm that it enforces read-only passwords, so none was created" in page
    assert 'class="secret"' not in page
    assert not re.search(r"[a-z2-9]{4}(-[a-z2-9]{4}){5}", page)
    assert app.test_store.list("alice") == []
    assert len(app.test_store.list("alice", include_revoked=True)) == 1
    assert _audit(caplog) == []


@pytest.mark.parametrize("rights", ["owner_only", "authenticated"])
def test_read_only_password_is_not_handed_out_by_an_old_config(serve_radicale, caplog, rights):
    app = _app_for(serve_radicale(rights))
    r = _create_read_only(signed_in(app))
    _assert_no_read_only_password(app, r, caplog)
    assert "can't check a read-only app password: PROPFIND /alice/ failed: HTTP 401" in caplog.text


@pytest.mark.usefixtures("groups_support")
def test_read_only_password_is_not_handed_out_if_radicale_lets_it_write(app, monkeypatch,
                                                                        caplog):
    from radicale_oauth_webview import rights

    # As from a Radicale that no longer gives rights the login's groups.
    monkeypatch.setattr(rights, "READ_ONLY_GROUP", "another")
    r = _create_read_only(signed_in(app))
    _assert_no_read_only_password(app, r, caplog)
    assert "the calendar server lets a read-only app password write" in caplog.text


def test_read_only_password_is_revoked_when_the_check_fails_unexpectedly(app, monkeypatch,
                                                                         caplog):
    def broken(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(DavClient, "can_write", broken)
    with pytest.raises(RuntimeError, match="boom"):
        _create_read_only(signed_in(app))
    assert app.test_store.list("alice") == []
    assert len(app.test_store.list("alice", include_revoked=True)) == 1
    assert _audit(caplog) == []


@pytest.mark.usefixtures("groups_support")
def test_read_only_password_is_revoked_when_its_last_use_cannot_be_cleared(app, monkeypatch,
                                                                           caplog):
    def locked(self, entry_id):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Store, "clear_last_used", locked)
    app.config["PROPAGATE_EXCEPTIONS"] = False  # answer as in production
    r = _create_read_only(signed_in(app))
    assert r.status_code == 500 and b'class="secret"' not in r.data
    assert app.test_store.list("alice") == []
    assert len(app.test_store.list("alice", include_revoked=True)) == 1
    assert _audit(caplog) == []


def test_read_only_password_is_revoked_when_radicale_is_down(app, caplog):
    app.config["RADICALE_INTERNAL_URL"] = "http://127.0.0.1:9"
    r = _create_read_only(signed_in(app))
    assert r.status_code == 502 and b"Calendar server unavailable" in r.data
    assert b'class="secret"' not in r.data
    assert app.test_store.list("alice") == []
    assert _audit(caplog) == []


@pytest.mark.parametrize("privileges, expected", [
    (["read"], False),
    (["read", "write"], True),
    (["read", "all"], True),
    (["read", "write-content"], True),
    (["read", "write-properties"], True),
    (["read", "bind"], True),
    (["read", "unbind"], True),
    ([], None),  # an answer that doesn't say what is granted
    (["write"], None),  # nor this one: reading is always among them
])
def test_can_write_reads_the_privileges_of_the_home(monkeypatch, privileges, expected):
    granted = "".join(f"<privilege><{name}/></privilege>" for name in privileges)
    answer = ('<multistatus xmlns="DAV:"><response><href>/alice/</href><propstat><prop>'
              f"<current-user-privilege-set>{granted}</current-user-privilege-set></prop>"
              "<status>HTTP/1.1 200 OK</status></propstat></response></multistatus>")
    client = DavClient("http://192.0.2.1:5232", "alice", "secret")
    monkeypatch.setattr(client.session, "request", lambda *args, **kwargs: SimpleNamespace(
        status_code=207, content=answer.encode()))
    if expected is None:
        with pytest.raises(DavError, match="no privileges"):
            client.can_write()
    else:
        assert client.can_write() is expected


def test_well_known_redirects_to_dav_host(app):
    c = app.test_client()
    for path in ("/.well-known/caldav", "/.well-known/carddav"):
        for method in ("GET", "PROPFIND"):
            r = c.open(path, method=method)
            assert r.status_code == 301
            assert r.headers["Location"] == "https://dav.example.com/"
    app.config["RADICALE_URL"] = ""
    assert c.get("/.well-known/caldav").status_code == 404


DAVX5 = "How to set up DAVx\u2075 on Android"
IOS = "How to set up an iPhone or iPad"
MAC = "How to set up a Mac"
THUNDERBIRD = "How to set up Thunderbird"


def setup_help(page):
    """{summary: body} of a page's setup help blocks, none of them opened."""
    return dict(re.findall(r'<details class="help">\s*<summary>(.*?)</summary>(.*?)</details>',
                           page, re.DOTALL))


def new_password_page(c):
    r = c.post("/settings/app-passwords", data={"label": "Phone", "csrf": "tok"})
    assert r.status_code == 200
    return r.get_data(as_text=True)


def test_settings_shows_setup_help_for_each_client(app):
    blocks = setup_help(signed_in(app).get("/settings").get_data(as_text=True))
    assert list(blocks) == [DAVX5, IOS, MAC, THUNDERBIRD]
    for summary, body in blocks.items():
        assert "<code>alice</code>" in body, summary
    assert "<code>https://dav.example.com/</code>" in blocks[DAVX5]
    assert "<code>https://dav.example.com/</code>" in blocks[THUNDERBIRD]
    assert "<code>dav.example.com</code>" in blocks[IOS]
    assert "server address <code>dav.example.com</code>" in blocks[MAC]
    # Both kinds of account or collection are explained.
    assert "CalDAV" in blocks[IOS] and "Add CardDAV Account" in blocks[IOS]
    assert "Other CalDAV Account" in blocks[MAC]
    assert ("<strong>Contacts</strong> \u2192 <strong>Add Account</strong> \u2192 "
            "<strong>Other Contacts Account</strong>") in blocks[MAC]
    assert "Create an app password" in blocks[DAVX5]
    assert "Find Calendars" in blocks[THUNDERBIRD]
    assert "Add CardDAV Address Book" in blocks[THUNDERBIRD]
    # At the root of its host there is no path to type in.
    assert "<strong>Manual</strong>" in blocks[MAC] and "Advanced" not in blocks[MAC]
    assert "/alice/" not in "".join(blocks.values())


def test_setup_help_keeps_the_port_in_a_server_address_at_the_root(app):
    app.config["RADICALE_URL"] = "https://dav.example.com:8443/"
    blocks = setup_help(signed_in(app).get("/settings").get_data(as_text=True))
    assert "<code>dav.example.com:8443</code>" in blocks[IOS]
    # The Manual account type has no port field.
    assert ("<strong>Manual</strong>, with server address "
            "<code>dav.example.com:8443</code>.") in blocks[MAC]


@pytest.mark.parametrize("url", ["https://[2001:db8::1/dav/", "https://dav.example.com]/"])
def test_setup_help_with_unparsable_url_keeps_the_pages_working(app, caplog, url):
    app.config["RADICALE_URL"] = url
    c = signed_in(app)
    r = c.get("/settings")
    assert r.status_code == 200
    assert list(setup_help(r.get_data(as_text=True))) == [DAVX5, THUNDERBIRD]
    page = new_password_page(c)
    # The one password that got stored is the one the user was shown.
    assert re.search(r'class="secret">[a-z0-9-]+<', page)
    assert [e.label for e in app.test_store.list("alice")] == ["Phone"]
    blocks = setup_help(page)
    assert list(blocks) == [DAVX5, THUNDERBIRD]
    for body in blocks.values():
        assert f"<code>{url}</code>" in body
    assert "RADICALE_URL can't be parsed as a URL" in caplog.text


@pytest.mark.parametrize("url, host, name, path, port, ssl", [
    ("https://calendar.example.com/dav/", "calendar.example.com", "calendar.example.com",
     "/dav/alice/", "443", "on"),
    ("https://calendar.example.com:8443/dav", "calendar.example.com:8443",
     "calendar.example.com", "/dav/alice/", "8443", "on"),
    ("http://[2001:db8::1]/dav/", "[2001:db8::1]", "[2001:db8::1]", "/dav/alice/", "80", "off"),
    ("calendar.example.com/dav/", "calendar.example.com", "calendar.example.com",
     "/dav/alice/", "443", "on"),
])
def test_setup_help_with_path_url_shows_server_path(app, url, host, name, path, port, ssl):
    app.config["RADICALE_URL"] = url
    c = signed_in(app)
    for page in (c.get("/settings").get_data(as_text=True), new_password_page(c)):
        blocks = setup_help(page)
        assert f"<code>{host}{path}</code>" in blocks[IOS]
        assert ("<strong>Advanced</strong>, with server address <code>" + name + "</code>, "
                f"server path <code>{path}</code>, port <code>{port}</code> and "
                f"<strong>Use SSL</strong> {ssl}.") in blocks[MAC]
        assert "Manual" not in blocks[MAC]
        assert f"<code>{url}</code>" in blocks[DAVX5]
        assert f"<code>{url}</code>" in blocks[THUNDERBIRD]


def test_setup_help_absent_without_radicale_url(app):
    app.config["RADICALE_URL"] = ""
    c = signed_in(app)
    for page in (new_password_page(c), c.get("/settings").get_data(as_text=True)):
        assert "<details" not in page and "How to set up" not in page


def test_created_page_has_setup_help_and_password(app):
    page = new_password_page(signed_in(app))
    password = re.search(r'class="secret">([a-z0-9-]+)<', page).group(1)
    assert page.count(password) == 1
    blocks = setup_help(page)
    assert list(blocks) == [DAVX5, IOS, MAC, THUNDERBIRD]
    for summary, body in blocks.items():
        assert "<code>alice</code>" in body, summary
        assert "dav.example.com" in body, summary
        # That has been done by the time this page is shown.
        assert "Create an app password" not in body, summary
        # Following a link would leave the only page that shows the password.
        assert "<a " not in body, summary


def test_site_name_in_header(app):
    assert b"Test Calendar" in app.test_client().get("/").data


def test_security_headers(app):
    r = app.test_client().get("/")
    assert r.headers["Content-Security-Policy"] == (
        "default-src 'none'; style-src 'self'; img-src 'self'; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
    assert r.headers["Cache-Control"] == "no-store"


# -- audit log ------------------------------------------------------------------

# No caplog.set_level() or at_level() for app.logger here: the app has to set the
# level itself, or gunicorn drops the lines.
def _audit(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("audit ")]


def test_audit_lines_for_sign_in_and_sign_out(app, monkeypatch, caplog):
    monkeypatch.setattr(app.extensions["oidc_client"], "authorize_access_token",
                        lambda: {"userinfo": {"preferred_username": "Alice"}})

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    # A sign-in or sign-out that fails logs nothing.
    with monkeypatch.context() as m:
        m.setattr(Store, "session_key", locked)
        with pytest.raises(sqlite3.OperationalError):
            app.test_client().get("/callback")
    alice = signed_in(app)
    with monkeypatch.context() as m:
        m.setattr(Store, "end_sessions", locked)
        with pytest.raises(sqlite3.OperationalError):
            alice.post("/logout", data={"csrf": "tok"})
    assert _audit(caplog) == []

    c = app.test_client()
    assert c.get("/callback").status_code == 302
    assert _audit(caplog) == ['audit action=sign-in user="alice"']

    # Sign-outs that are refused log nothing.
    assert c.post("/logout").status_code == 400  # no CSRF token
    assert app.test_client().post("/logout", data={"csrf": "tok"}).status_code == 400
    assert len(_audit(caplog)) == 1

    with c.session_transaction() as s:
        token = s["csrf"]
    assert c.post("/logout", data={"csrf": token}).status_code == 302
    assert _audit(caplog)[1:] == ['audit action=sign-out user="alice"']


@pytest.mark.parametrize("claim, groups, shown", [
    ('eve\nFAKE "x"', ["cal"], r"eve\x0aFAKE \x22x\x22"),  # not a valid username
    ("Eve", ["other"], "Eve"),  # not in an allowed group
    ("e" * 200, ["cal"], "e" * 128 + "..."),
    (5, ["cal"], ""),  # not text
])
def test_audit_line_for_a_refused_sign_in(app, monkeypatch, caplog, claim, groups, shown):
    monkeypatch.setitem(app.config, "ALLOWED_GROUPS", {"cal"})
    # The line shows the configured username claim, not the default one.
    monkeypatch.setitem(app.config, "USERNAME_CLAIM", "nickname")
    claims = {"nickname": claim, "preferred_username": "bob", "groups": groups}
    monkeypatch.setattr(app.extensions["oidc_client"], "authorize_access_token",
                        lambda: {"userinfo": claims})
    assert app.test_client().get("/callback").status_code == 403
    assert _audit(caplog) == [f'audit action=sign-in-refused user="{shown}"']


def test_audit_lines_for_app_passwords(app, caplog):
    c = signed_in(app)
    r = c.post("/settings/app-passwords", data={"csrf": "tok", "label": "a\nb user=bob"})
    assert r.status_code == 200
    [entry] = app.test_store.list("alice")
    theirs, password = app.test_store.create("bob", "Phone")
    # Another user's password, then her own twice: only one of the three revokes.
    for entry_id in (theirs.id, entry.id, entry.id):
        r = c.post(f"/settings/app-passwords/{entry_id}/revoke", data={"csrf": "tok"})
        assert r.status_code == 302
    assert app.test_store.verify("bob", password)
    assert _audit(caplog) == [
        f'audit action=app-password-create user="alice" id="{entry.id}" label="a b user=bob"'
        ' expires_days="never"',
        f'audit action=app-password-revoke user="alice" id="{entry.id}"']


def test_audit_log_never_holds_the_generated_password(app, caplog):
    c = signed_in(app)
    r = c.post("/settings/app-passwords", data={"csrf": "tok", "label": "Pixel"})
    password = re.search(rb'class="secret">([a-z0-9-]+)<', r.data).group(1).decode()
    assert len(_audit(caplog)) == 1  # the creation is in the log
    for secret in (password, password.replace("-", ""),
                   service.service_password(app.radicale["secret"], "alice"),
                   app.test_store.session_key("alice")):
        assert secret not in caplog.text


def test_audit_lines_for_collections(app, monkeypatch, caplog):
    c = signed_in(app)
    make_calendar(c, "Home", "tasks")
    [coll] = dav_for(app).list_collections()
    url = f"/settings/collections/{coll.id}"
    created = f'audit action=collection-create user="alice" id="{coll.id}" kind="tasks" name="Home"'
    assert _audit(caplog) == [created]

    # A change the calendar server refuses logs nothing.
    def fail(*args):
        raise DavError("refused")

    with monkeypatch.context() as m:
        for method in ("create_collection", "update_collection", "delete_collection"):
            m.setattr(DavClient, method, fail)
        for target, form in (("/settings/collections", {"kind": "tasks", "name": "Work"}),
                             (url, {"name": "Work"}),
                             (url + "/delete", {"confirm_name": "Home"})):
            assert c.post(target, data={"csrf": "tok", **form}).status_code == 502
    assert _audit(caplog) == [created]

    # A rename, a change of color only, a wrong confirmation name, the deletion.
    for target, form in ((url, {"name": "Chores", "color": "#123456"}),
                         (url, {"name": "Chores", "color": "#654321"}),
                         (url + "/delete", {"confirm_name": "Home"}),
                         (url + "/delete", {"confirm_name": "Chores"})):
        assert c.post(target, data={"csrf": "tok", **form}).status_code == 302
    assert dav_for(app).list_collections() == []
    assert _audit(caplog)[1:] == [
        f'audit action=collection-rename user="alice" id="{coll.id}" name="Chores"',
        f'audit action=collection-delete user="alice" id="{coll.id}" name="Chores"']


def test_audit_line_for_an_import(app, caplog):
    c = signed_in(app)
    assert import_file(c, ics_file(vevent("a"))[:-30]).status_code == 400
    assert _audit(caplog) == []
    assert import_file(c, ics_file(vevent("a")), 'x id="y"').status_code == 302
    [coll] = dav_for(app).list_collections()
    assert _audit(caplog) == [
        f'audit action=collection-import user="alice" id="{coll.id}" name="x id=\\x22y\\x22"']


# -- helpers ------------------------------------------------------------------------

@pytest.mark.parametrize("claims,cfg,expected", [
    ({"preferred_username": "Bob"}, {}, "bob"),
    ({"preferred_username": "Bob"}, {"LOWERCASE_USERNAMES": False}, "Bob"),
    ({"email": "a@b.c", "email_verified": True}, {"USERNAME_CLAIM": "email"}, "a@b.c"),
    ({"email": "a@b.c", "email_verified": False}, {"USERNAME_CLAIM": "email"}, None),
    ({"email": "a@b.c"}, {"USERNAME_CLAIM": "email"}, None),
    ({"preferred_username": "bob", "groups": ["cal"]}, {"ALLOWED_GROUPS": {"cal"}}, "bob"),
    ({"preferred_username": "bob", "groups": ["x"]}, {"ALLOWED_GROUPS": {"cal"}}, None),
    ({"preferred_username": "bob"}, {"ALLOWED_GROUPS": {"cal"}}, None),
    ({"preferred_username": 5}, {}, None),
    # The Kelvin sign lowercases to an ASCII k.
    ({"preferred_username": "\u212aate"}, {}, None),
    ({"preferred_username": "Kate"}, {}, "kate"),
    ({"preferred_username": "alice\n"}, {}, None),
])
def test_username_from_claims(claims, cfg, expected):
    assert username_from_claims(claims, {**BASE_CFG, **cfg}) == expected


def test_clean_color_and_clock():
    assert clean_color("#AABBCCFF") == "#aabbcc"
    assert clean_color("red;}body{display:none") == "#2f5bd3"
    from datetime import datetime
    assert fmt_clock(datetime(2026, 1, 1, 15, 30), False) == "3:30pm"
    assert fmt_clock(datetime(2026, 1, 1, 0, 0), False) == "12am"
    assert fmt_clock(datetime(2026, 1, 1, 15, 30), True) == "15:30"


def _theme(css, dark):
    """The stylesheet's color variables as the light or the dark theme sets them."""
    light, rest = css.split("@media (prefers-color-scheme: dark)")
    declaration = r"(--[\w-]+): (#[0-9a-fA-F]+)"
    variables = dict(re.findall(declaration, light))
    if dark:
        variables.update(re.findall(declaration, rest.split("* {")[0]))
    return variables


def _winner(css, selector_end, prop):
    """The selector and value of prop in the strongest rule whose selector ends with selector_end.

    This doesn't check that a rule matches any element of a page."""
    found = []
    rules = re.findall(r"^([^{}\n]*?) \{([^}]*)\}", css, re.M)
    for order, (selector, body) in enumerate(rules):
        value = re.search(rf"(?<![\w-]){prop}: ([^;}}]+)", body)
        if value and selector.endswith(selector_end):
            elements = re.findall(r"(?:^| )[a-z]", selector)
            strength = (selector.count("."), len(elements), order)
            found.append((*strength, selector, value.group(1).strip()))
    return max(found)[-2:]


def _color(value, variables):
    name = re.fullmatch(r"var\((--[\w-]+)\)", value)
    value = variables[name.group(1)] if name else value
    if len(value) == 4:  # #rgb
        value = "#" + "".join(2 * digit for digit in value[1:])
    return value


def _contrast(a, b):
    """The WCAG contrast ratio of two #rrggbb colors."""
    def luminance(color):
        channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    low, high = sorted([luminance(a), luminance(b)])
    return (high + 0.05) / (low + 0.05)


# The .daynum case is today's number in a cell outside the shown month, where the td.out
# rule matches too. Each case names the rule that has to supply both colors, because
# _winner() compares selectors only by how they end.
@pytest.mark.parametrize("selector,rule", [
    ("button.danger-solid", "button.danger-solid"),
    (".daynum", ".month td.today .daynum"),
])
@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_text_contrast_in_both_themes(selector, rule, dark):
    css = (Path(web.__file__).parent / "static" / "style.css").read_text(encoding="utf-8")
    variables = _theme(css, dark)
    colors = []
    for prop in ("color", "background"):
        winner, value = _winner(css, selector, prop)
        assert winner == rule
        colors.append(_color(value, variables))
    assert _contrast(*colors) >= 4.5  # WCAG AA for normal text


def test_today_outside_the_shown_month_has_both_cell_classes(app, monkeypatch):
    class FirstOfDecember(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 1, 12, tzinfo=tz)

    monkeypatch.setattr(web, "datetime", FirstOfDecember)
    monkeypatch.setattr(web, "time_now", lambda: int(time.time()))  # the session stays fresh
    # November's last week ends in December.
    body = signed_in(app).get("/calendar?month=2026-11").data.decode()
    assert '<table class="month">' in body
    cell = r'<td class="out today">\s*<a class="daynum" href="[^"]*">(\d+)</a>'
    assert re.findall(cell, body) == ["1"]


def test_exception_log_line_escapes_the_request_path(app, caplog):
    @app.route("/boom/<rest>")
    def boom(rest):
        raise RuntimeError("kaboom")

    app.config.update(TESTING=False, PROPAGATE_EXCEPTIONS=False)
    with caplog.at_level(logging.ERROR, logger=app.logger.name):
        r = app.test_client().get("/boom/a%0aFAKE%20LINE%c2%85x")
    assert r.status_code == 500
    records = [rec for rec in caplog.records if rec.getMessage().startswith("Exception on")]
    assert len(records) == 1
    assert records[0].getMessage() == "Exception on /boom/a\\x0aFAKE LINE\\x85x [GET]"
    assert records[0].exc_info[0] is RuntimeError


def test_web_image_lock_pins_every_requirement_of_the_web_extra_with_hashes():
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    from packaging.version import Version

    root = Path(__file__).resolve().parent.parent
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    block = re.search(r"^web = \[(.*?)^\]", pyproject, re.S | re.M).group(1)
    wanted = [Requirement(m) for m in re.findall(r'"([^"]+)"', block)]
    assert len(wanted) >= 9

    lock = (root / "docker" / "requirements-web.txt").read_text(encoding="utf-8")
    entries = {}
    backslash = "\\"
    pattern = (r"^([A-Za-z0-9._-]+)==(\S+) " + re.escape(backslash) + r"\n"
               r"(?:    --hash=sha256:[0-9a-f]{64}(?: " + re.escape(backslash) + r")?\n)+")
    for m in re.finditer(pattern, lock, re.M):
        entries[canonicalize_name(m.group(1))] = Version(m.group(2))
    # Every non-comment line of the lock is a pinned, hashed entry.
    assert len(entries) == len(re.findall(r"^[A-Za-z0-9._-]+==", lock, re.M))
    for req in wanted:
        version = entries.get(canonicalize_name(req.name))
        assert version is not None, f"{req.name} is not pinned in docker/requirements-web.txt"
        assert req.specifier.contains(version), f"{req.name} {version} is outside {req.specifier}"
