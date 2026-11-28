"""The plugin inside a real Radicale over HTTP, and its _login check called directly."""

import re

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


def test_reference_config_answers_failed_logins_at_once(radicale_server, tmp_path):
    """A failed login mustn't hold one of Radicale's few connections for seconds."""
    import base64
    import io
    import time
    from pathlib import Path

    import radicale
    from radicale import config

    path = Path(__file__).resolve().parent.parent / "config" / "radicale" / "config"
    configuration = config.load([(str(path), False)])
    # Under pytest Radicale pauses for exactly `delay`, so a small one would slip under the
    # timing check below; check the value itself too.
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
    # A new Application starts with no constant-time padding, so this sees only `delay`.
    wrong = "Basic " + base64.b64encode(b"alice:wrong-password").decode()
    for authorization in (wrong, None):  # a wrong password, and no credentials at all
        code, seconds = request(authorization)
        assert code == 401
        assert seconds < 0.5
    right = "Basic " + base64.b64encode(f"alice:{pw}".encode()).decode()
    assert request(right)[0] == 207  # the shipped config still signs devices in
