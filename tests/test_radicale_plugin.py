"""The plugin inside a real Radicale over HTTP, and its _login check called directly."""

import re
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

import pytest
import requests

from radicale_oauth_webview import service


ICS = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\nBEGIN:VEVENT\r\n"
       "UID:bobs-event\r\nDTSTAMP:20240101T000000Z\r\nDTSTART:20240102T100000Z\r\n"
       "SUMMARY:Private\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")


def propfind(server, path, user, password):
    return requests.request("PROPFIND", server["url"] + path, auth=(user, password),
                            headers={"Depth": "0"}, timeout=10).status_code


def test_app_password_grants_access(radicale_server):
    _, pw = radicale_server["store"].create("alice", "Phone")
    assert propfind(radicale_server, "/alice/", "alice", pw) == 207
    assert propfind(radicale_server, "/alice/", "Alice", pw) == 207  # lc_username


def test_cli_never_hands_out_a_password_for_a_name_radicale_lowercases(
        radicale_server, capsys):
    from radicale_oauth_webview.cli import main as cli_main

    db = radicale_server["db"]
    # The operator types the name as the user does; nothing may be created for it.
    assert cli_main(["--db", db, "create", "Alice", "Phone"]) == 2
    assert "password:" not in capsys.readouterr().out
    assert radicale_server["store"].list(include_revoked=True) == []
    # The suggested lowercase name gives a password that logs in as the user types it.
    assert cli_main(["--db", db, "create", "alice", "Phone"]) == 0
    pw = re.search(r"password: (\S+)", capsys.readouterr().out).group(1)
    assert propfind(radicale_server, "/alice/", "Alice", pw) == 207


def test_wrong_or_revoked_password_denied(radicale_server):
    entry, pw = radicale_server["store"].create("alice", "Phone")
    assert propfind(radicale_server, "/alice/", "alice", "nope") == 401
    assert propfind(radicale_server, "/alice/", "bob", pw) == 401
    radicale_server["store"].revoke(entry.id)
    assert propfind(radicale_server, "/alice/", "alice", pw) == 401


def test_expired_password_is_denied(radicale_server):
    store = radicale_server["store"]
    entry, pw = store.create("alice", "Guest", 1)
    assert propfind(radicale_server, "/alice/", "alice", pw) == 207
    with closing(sqlite3.connect(radicale_server["db"])) as db, db:
        db.execute("UPDATE app_passwords SET expires_at = ?, last_used_at = NULL"
                   " WHERE id = ?", (int(time.time()) - 1, entry.id))
    assert propfind(radicale_server, "/alice/", "alice", pw) == 401
    assert store.list("alice")[0].last_used_at is None  # not recorded as a use


def test_login_survives_a_locked_database(radicale_server, caplog):
    store = radicale_server["store"]
    _, pw = store.create("alice", "Phone")

    def warnings():
        return [r for r in caplog.records
                if r.levelname == "WARNING" and "can't record" in r.getMessage()]

    with closing(sqlite3.connect(radicale_server["db"])) as other:
        other.execute("BEGIN IMMEDIATE")  # another process holds the write lock
        start = time.monotonic()
        assert propfind(radicale_server, "/alice/", "alice", pw) == 207
        assert time.monotonic() - start < 1.5
        assert propfind(radicale_server, "/alice/", "alice", "wrong") == 401
        assert store.list("alice")[0].last_used_at is None
    assert len(warnings()) == 1
    assert pw not in caplog.text and pw.replace("-", "") not in caplog.text

    assert propfind(radicale_server, "/alice/", "alice", pw) == 207
    assert store.list("alice")[0].last_used_at is not None
    # A recent last use needs no write, so a lock is not even noticed.
    with closing(sqlite3.connect(radicale_server["db"])) as other:
        other.execute("BEGIN IMMEDIATE")
        assert propfind(radicale_server, "/alice/", "alice", pw) == 207
    assert len(warnings()) == 1


def test_database_error_on_lookup_refuses_the_login(radicale_server, monkeypatch):
    _, pw = radicale_server["store"].create("alice", "Phone")
    auth = padded_auth(failed_auth_delay_min=0, failed_auth_delay_max=0)

    def broken(login, password):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(auth._store, "verify", broken)
    assert auth._check("alice", pw) == ""


def test_owner_only_still_enforced(radicale_server):
    store = radicale_server["store"]
    _, pw = store.create("alice", "Phone")
    _, bobs = store.create("bob", "Phone")
    url = radicale_server["url"]
    bob_auth, alice_auth = ("bob", bobs), ("alice", pw)

    def call(method, path, auth, **kw):
        return requests.request(method, url + path, auth=auth, timeout=10, **kw)

    # Radicale checks rights before it looks at the path, so a missing /bob/ and
    # an existing one answer alike.
    assert propfind(radicale_server, "/bob/", "alice", pw) == 403
    assert call("MKCALENDAR", "/bob/cal/", bob_auth).status_code == 201
    mine = call("PUT", "/bob/cal/a.ics", bob_auth, data=ICS,
                headers={"Content-Type": "text/calendar"})
    assert mine.status_code == 201

    assert propfind(radicale_server, "/bob/", "alice", pw) == 403
    listing = call("PROPFIND", "/bob/", alice_auth, headers={"Depth": "1"})
    assert listing.status_code == 403 and "/bob/cal/" not in listing.text
    assert call("GET", "/bob/cal/a.ics", alice_auth).status_code == 403
    attack = call("PUT", "/bob/cal/evil.ics", alice_auth,
                  data=ICS.replace("bobs-event", "evil"),
                  headers={"Content-Type": "text/calendar"})
    assert attack.status_code == 403
    overwrite = call("PUT", "/bob/cal/a.ics", alice_auth,
                     data=ICS.replace("Private", "Hacked"),
                     headers={"Content-Type": "text/calendar"})
    assert overwrite.status_code == 403
    assert call("DELETE", "/bob/cal/a.ics", alice_auth).status_code == 403

    # Bob's data is untouched.
    assert call("GET", "/bob/cal/evil.ics", bob_auth).status_code == 404
    kept = call("GET", "/bob/cal/a.ics", bob_auth)
    assert kept.status_code == 200 and "UID:bobs-event" in kept.text
    assert "SUMMARY:Private" in kept.text and "Hacked" not in kept.text


def test_service_credential_bound_to_user(radicale_server):
    secret = radicale_server["secret"]
    alice_svc = service.service_password(secret, "alice")
    assert propfind(radicale_server, "/alice/", "alice", alice_svc) == 207
    assert propfind(radicale_server, "/bob/", "bob", alice_svc) == 401
    forged = service.service_password("x" * 40, "alice")
    assert propfind(radicale_server, "/alice/", "alice", forged) == 401
    assert propfind(radicale_server, "/alice/", "alice", service.PREFIX) == 401


def test_dav_prefix_behind_proxy_and_plain_internally(radicale_server, tmp_path, monkeypatch):
    """Single-hostname option (script_name=/dav): proxied requests use /dav/..., internal ones don't."""
    import io
    import radicale
    from radicale import config

    configuration = config.load()
    configuration.update({
        "server": {"script_name": "/dav"},
        "auth": {"type": "radicale_oauth_webview.auth", "delay": "0"},
        "rights": {"type": "owner_only"},
        "storage": {"filesystem_folder": str(tmp_path / "prefixed")},
        "logging": {"level": "warning"},
    }, "test", privileged=True)
    app = radicale.Application(configuration)
    _, pw = radicale_server["store"].create("alice", "Phone")
    import base64
    auth = "Basic " + base64.b64encode(f"alice:{pw}".encode()).decode()

    def call(path, proxied):
        environ = {"REQUEST_METHOD": "PROPFIND", "PATH_INFO": path, "SCRIPT_NAME": "",
                   "SERVER_NAME": "x", "SERVER_PORT": "80", "SERVER_PROTOCOL": "HTTP/1.1",
                   "REMOTE_ADDR": "192.0.2.1", "wsgi.url_scheme": "http", "wsgi.errors": io.StringIO(),
                   "wsgi.input": io.BytesIO(b""), "CONTENT_LENGTH": "0", "HTTP_DEPTH": "0",
                   "HTTP_AUTHORIZATION": auth}
        if proxied:
            environ["HTTP_X_FORWARDED_FOR"] = "203.0.113.5"
            environ["HTTP_X_FORWARDED_PROTO"] = "https"
        status = {}
        body = b"".join(app(environ, lambda s, h: status.setdefault("code", int(s.split()[0]))))
        return status["code"], body

    code, body = call("/dav/alice/", proxied=True)
    assert code == 207 and b"<href>/dav/alice/</href>" in body
    code, body = call("/alice/", proxied=False)
    assert code == 207 and b"<href>/alice/</href>" in body


def test_service_secret_that_is_not_utf8_stops_radicale(tmp_path, monkeypatch):
    """On Linux os.environ holds a byte that is not UTF-8 as a lone surrogate."""
    radicale = pytest.importorskip("radicale")
    from radicale import config

    monkeypatch.setenv("RADICALE_APPPASS_DB", str(tmp_path / "apppass.db"))
    monkeypatch.setenv("RADICALE_APPPASS_SERVICE_SECRET", "s" * 40 + "\udc80")
    configuration = config.load()
    configuration.update({
        "auth": {"type": "radicale_oauth_webview.auth"},
        "storage": {"filesystem_folder": str(tmp_path / "collections")},
    }, "test", privileged=True)
    with pytest.raises(RuntimeError) as e:
        radicale.Application(configuration)
    assert str(e.value) == "RADICALE_APPPASS_SERVICE_SECRET must be valid UTF-8"
    # An encoding error in the traceback would name the byte and its position.
    assert e.value.__context__ is None


def test_service_credential_disabled_without_secret(radicale_server, monkeypatch):
    # verify() with no secret configured must never succeed
    assert not service.verify(None, "alice", service.service_password("s" * 40, "alice"))


def test_plugin_refuses_invalid_username_itself(radicale_server):
    # Radicale 3.7.2+ refuses a login with control characters before the plugin
    # runs by default, but older versions, and validate_user_value = strict for
    # a trailing newline, pass it through, so the plugin must check too. The
    # fixture provides the environment the plugin reads.
    from radicale import config

    from radicale_oauth_webview.auth import Auth

    secret = radicale_server["secret"]
    auth = Auth(config.load())
    assert auth._login("alice", service.service_password(secret, "alice")) == "alice"
    assert auth._login("alice\n", service.service_password(secret, "alice\n")) == ""


def test_username_with_misplaced_at_sign_is_refused_by_plugin_and_radicale(radicale_server):
    """Radicale refuses "alice@" and "a@b@c" itself, even with a valid credential, so
    the plugin's store must not hand out names like that."""
    from radicale import config

    from radicale_oauth_webview.auth import Auth

    secret = radicale_server["secret"]
    auth = Auth(config.load())
    for name in ("alice@", "a@b@c"):
        svc = service.service_password(secret, name)
        assert propfind(radicale_server, "/" + name + "/", name, svc) == 401
        assert auth._login(name, svc) == ""
    # One "@" in the middle is fine for both.
    name = "alice@example.com"
    svc = service.service_password(secret, name)
    assert propfind(radicale_server, "/" + name + "/", name, svc) == 207
    assert auth._login(name, svc) == name


def test_reference_config_pads_failed_logins_only_to_the_minimum(radicale_server, tmp_path,
                                                                 monkeypatch):
    """A failed login is padded to failed_auth_delay_min, with no `delay` on top."""
    import base64
    import io
    import time
    from pathlib import Path

    import radicale
    from radicale import config

    path = Path(__file__).resolve().parent.parent / "config" / "radicale" / "config"
    configuration = config.load([(str(path), False)])
    assert configuration.get("auth", "delay") == 0
    configuration.update({"storage": {"filesystem_folder": str(tmp_path / "collections")},
                          "logging": {"level": "warning"}}, "test", privileged=True)
    app = radicale.Application(configuration)

    def request(authorization):
        environ = {"REQUEST_METHOD": "PROPFIND", "PATH_INFO": "/alice/", "SCRIPT_NAME": "",
                   "SERVER_NAME": "x", "SERVER_PORT": "80", "SERVER_PROTOCOL": "HTTP/1.1",
                   "REMOTE_ADDR": "192.0.2.1", "wsgi.url_scheme": "http",
                   "wsgi.errors": io.StringIO(), "wsgi.input": io.BytesIO(b""),
                   "CONTENT_LENGTH": "0", "HTTP_DEPTH": "0"}
        if authorization:
            environ["HTTP_AUTHORIZATION"] = authorization
        status = {}
        start = time.monotonic()
        b"".join(app(environ, lambda s, h: status.setdefault("code", int(s.split()[0]))))
        return status["code"], time.monotonic() - start

    _, pw = radicale_server["store"].create("alice", "Phone")
    fake_plugin_time(monkeypatch)
    # Every pause, the plugin's and Radicale's own. The plugin's clock stands still,
    # so it asks for its whole padding target.
    pauses, sleep = [], time.sleep
    monkeypatch.setattr(time, "sleep", lambda s: (pauses.append(s), sleep(s)))
    # No credentials never reach the plugin, so nothing pads the answer.
    assert request(None)[0] == 401
    assert pauses == []
    # A wrong password is padded to the default failed_auth_delay_min of 0.5 seconds.
    wrong = "Basic " + base64.b64encode(b"alice:wrong-password").decode()
    code, seconds = request(wrong)
    assert code == 401
    assert seconds >= 0.45
    assert pauses == [0.5]
    right = "Basic " + base64.b64encode(f"alice:{pw}".encode()).decode()
    assert request(right)[0] == 207  # the shipped config still signs devices in


def padded_auth(**options):
    """The plugin with the given [auth] failed_auth_delay_* options, on any Radicale."""
    from radicale import config

    from radicale_oauth_webview import auth as plugin

    configuration = config.load()
    if "failed_auth_delay_min" in config.DEFAULT_CONFIG_SCHEMA["auth"]:
        configuration.update({"auth": {k: str(v) for k, v in options.items()}}, "test")
        auth = plugin.Auth(configuration)
    else:
        defaults = dict(plugin.FAILED_DELAY_DEFAULTS)
        plugin.FAILED_DELAY_DEFAULTS.update(options)
        try:
            auth = plugin.Auth(configuration)
        finally:
            plugin.FAILED_DELAY_DEFAULTS.clear()
            plugin.FAILED_DELAY_DEFAULTS.update(defaults)
    # Open the database once, untimed, so the first timed check isn't slow for that.
    auth._check("alice", "warm-up")
    return auth


def timed_login(auth, login, password):
    import time

    start = time.monotonic()
    user = auth._login(login, password)
    return user, time.monotonic() - start


def fake_plugin_time(monkeypatch):
    """Give the plugin a clock that moves only when a test moves it, so a busy machine
    can't change how long a check seems to take. The returned object also lists the
    pauses the plugin asks for, which are still taken."""
    from radicale_oauth_webview import auth as plugin

    clock = SimpleNamespace(now=0.0, slept=[])

    def sleep(seconds):
        clock.slept.append(seconds)
        time.sleep(seconds)

    monkeypatch.setattr(plugin, "time",
                        SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    return clock


def slow_once(auth, clock, seconds):
    """Make the next app password check take `seconds` on the plugin's clock, like one
    on a stalled disk."""
    verify, calls = auth._store.verify, []

    def stalled(login, password):
        if not calls:
            calls.append(login)
            clock.now += seconds
        return verify(login, password)

    auth._store.verify = stalled


def test_failed_logins_are_padded_and_successful_ones_are_not(radicale_server, monkeypatch):
    _, pw = radicale_server["store"].create("alice", "Phone")
    auth = padded_auth(failed_auth_delay_min=0.3, failed_auth_delay_max=1.0)
    clock = fake_plugin_time(monkeypatch)
    secret = radicale_server["secret"]
    for login, password in (("alice", "wrong"), ("bob", pw), ("alice\n", pw),
                            ("alice", service.service_password("x" * 40, "alice"))):
        user, seconds = timed_login(auth, login, password)
        assert user == ""
        assert seconds >= 0.28
    assert clock.slept == [0.3] * 4  # to the minimum, not the maximum
    clock.slept.clear()
    for password in (pw, service.service_password(secret, "alice")):
        assert auth._login("alice", password) == "alice"
    assert clock.slept == []


def test_password_with_a_lone_surrogate_is_padded_like_a_wrong_one(radicale_server,
                                                                   monkeypatch):
    _, pw = radicale_server["store"].create("alice", "Phone")
    auth = padded_auth(failed_auth_delay_min=0.3, failed_auth_delay_max=1.0)
    clock = fake_plugin_time(monkeypatch)
    for password in ("\ud800", pw + "\udc80", service.PREFIX + "\ud800"):
        user, seconds = timed_login(auth, "alice", password)
        assert user == ""
        assert seconds >= 0.28
    assert clock.slept == [0.3] * 3


def test_password_with_a_lone_surrogate_gets_401_not_500(radicale_server):
    import base64

    _, pw = radicale_server["store"].create("alice", "Phone")

    def propfind_unicode_escape(credentials):
        # Radicale decodes the credentials with the charset the client names, so
        # unicode_escape turns the text \ud800 into a lone surrogate.
        return requests.request(
            "PROPFIND", radicale_server["url"] + "/alice/",
            headers={"Depth": "0", "Content-Type": "text/xml; charset=unicode_escape",
                     "Authorization": "Basic " + base64.b64encode(credentials).decode()},
            timeout=10)

    assert propfind_unicode_escape(b"alice:\\ud800").status_code == 401
    assert propfind_unicode_escape(b"alice:svc1:\\udc80").status_code == 401
    assert propfind_unicode_escape(b"alice:" + pw.encode()).status_code == 207


def test_slow_failure_raises_padding_for_later_ones(radicale_server, monkeypatch):
    auth = padded_auth(failed_auth_delay_min=0, failed_auth_delay_max=1.0)
    clock = fake_plugin_time(monkeypatch)
    assert auth._login("bob", "wrong") == ""  # nothing to pad to yet
    slow_once(auth, clock, 0.3)
    assert auth._login("alice", "wrong") == ""  # slow enough by itself
    assert clock.slept == []
    user, seconds = timed_login(auth, "bob", "wrong")
    assert user == "" and seconds >= 0.28
    assert clock.slept == [0.3]


@pytest.mark.parametrize("learn, padding", [(True, [0.3]), (False, [])])
def test_failure_slower_than_the_cap(radicale_server, monkeypatch, learn, padding):
    auth = padded_auth(failed_auth_delay_min=0, failed_auth_delay_max=0.3,
                       failed_auth_delay_learn_from_outliers=learn)
    clock = fake_plugin_time(monkeypatch)
    slow_once(auth, clock, 0.6)
    assert auth._login("alice", "wrong") == ""
    assert clock.slept == []
    user, seconds = timed_login(auth, "bob", "wrong")
    assert user == "" and seconds >= sum(padding) - 0.02
    assert clock.slept == padding


def test_zero_bounds_turn_padding_off(radicale_server, monkeypatch):
    auth = padded_auth(failed_auth_delay_min=0, failed_auth_delay_max=0)
    clock = fake_plugin_time(monkeypatch)
    slow_once(auth, clock, 0.3)
    assert auth._login("alice", "wrong") == ""
    assert auth._login("bob", "wrong") == ""
    assert clock.slept == []
