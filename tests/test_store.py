import re

import pytest

from radicale_oauth_webview import store as store_mod
from radicale_oauth_webview.cli import main as cli_main
from radicale_oauth_webview.store import Store, generate_password


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "apppass.db"))


def test_generated_password_format():
    pw = generate_password()
    assert re.fullmatch(r"([a-z2-9]{4}-){5}[a-z2-9]{4}", pw)
    assert not set(pw.replace("-", "")) & set("01ilo")


def test_create_and_verify(store):
    entry, pw = store.create("alice", "Phone")
    assert store.verify("alice", pw)
    assert store.verify("alice", pw.replace("-", "").upper())
    assert not store.verify("bob", pw)
    assert not store.verify("alice", "wrong")
    assert not store.verify("alice", "")
    assert [e.id for e in store.list("alice")] == [entry.id]


def test_plaintext_not_stored(store, tmp_path):
    _, pw = store.create("alice", "Phone")
    raw = (tmp_path / "apppass.db").read_bytes()
    assert pw.encode() not in raw and pw.replace("-", "").encode() not in raw


def test_revoke_requires_owner(store):
    entry, pw = store.create("alice", "Phone")
    assert not store.revoke(entry.id, username="bob")
    assert store.verify("alice", pw)
    assert store.revoke(entry.id, username="alice")
    assert not store.verify("alice", pw)
    assert not store.revoke(entry.id, username="alice")
    assert store.list("alice") == []
    assert len(store.list("alice", include_revoked=True)) == 1


def test_session_keys(store):
    assert store.session_key("alice") is None
    key = store.session_key("alice", create=True)
    assert len(key) >= 43 and store.session_key("alice", create=True) == key
    bobs = store.session_key("bob", create=True)
    store.end_sessions("alice")
    new = store.session_key("alice")
    assert new and new != key
    assert store.session_key("bob") == bobs  # untouched
    store.end_sessions("carol")  # a user without a key gets a fresh one
    assert store.session_key("carol")


def test_last_used_throttled(store, monkeypatch):
    _, pw = store.create("alice", "Phone")
    now = [1_000_000]
    monkeypatch.setattr(store_mod.time, "time", lambda: now[0])
    store.verify("alice", pw)
    assert store.list("alice")[0].last_used_at == 1_000_000
    now[0] += 10
    store.verify("alice", pw)
    assert store.list("alice")[0].last_used_at == 1_000_000
    now[0] += store_mod.LAST_USED_RESOLUTION
    store.verify("alice", pw)
    assert store.list("alice")[0].last_used_at == now[0]


@pytest.mark.parametrize("username", ["", "../etc", "a/b", "a b", ".hidden", "x" * 200,
                                      "alice\n", "alice\r\n", "\nalice"])
def test_rejects_bad_usernames(store, username):
    with pytest.raises(ValueError):
        store.create(username, "Phone")


@pytest.mark.parametrize("label", ["", "   ", "x" * 65])
def test_rejects_bad_labels(store, label):
    with pytest.raises(ValueError):
        store.create("alice", label)


def test_cli_roundtrip(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    assert cli_main(["--db", db, "create", "alice", "Laptop"]) == 0
    out = capsys.readouterr().out
    pw = re.search(r"password: (\S+)", out).group(1)
    entry_id = re.search(r"id:\s+(\S+)", out).group(1)
    assert Store(db).verify("alice", pw)
    assert cli_main(["--db", db, "revoke", entry_id]) == 0
    assert not Store(db).verify("alice", pw)
    assert cli_main(["--db", db, "revoke", entry_id]) == 1


def test_cli_revoke_user(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    store = Store(db)
    _, phone = store.create("alice", "Phone")
    _, laptop = store.create("alice", "Laptop")
    _, bobs = store.create("bob", "Phone")
    alice_key = store.session_key("alice", create=True)
    bob_key = store.session_key("bob", create=True)
    assert cli_main(["--db", db, "revoke-user", "alice"]) == 0
    assert "revoked 2 app passwords; web sessions signed out" in capsys.readouterr().out
    assert not store.verify("alice", phone) and not store.verify("alice", laptop)
    assert store.session_key("alice") != alice_key
    # bob is untouched.
    assert store.verify("bob", bobs) and store.session_key("bob") == bob_key
    assert cli_main(["--db", db, "revoke-user", "alice"]) == 0
    assert "revoked 0 app passwords" in capsys.readouterr().out
    assert cli_main(["--db", db, "revoke-user", "bob"]) == 0
    assert "revoked 1 app password;" in capsys.readouterr().out
    assert not store.verify("bob", bobs)


@pytest.mark.parametrize("username,code", [("Alice", 1), ("alcie", 1), ("../x", 2)])
def test_cli_revoke_user_refuses_unknown_or_invalid_names(tmp_path, capsys, username, code):
    db = str(tmp_path / "cli.db")
    store = Store(db)
    _, pw = store.create("alice", "Phone")
    key = store.session_key("alice", create=True)
    assert cli_main(["--db", db, "revoke-user", username]) == code
    assert "error:" in capsys.readouterr().err
    assert store.verify("alice", pw)
    assert store.session_key("alice") == key
    assert store.session_key(username) is None  # nothing stored for the bad name


def test_cli_revoke_user_ends_sessions_before_revoking(tmp_path, monkeypatch):
    # The other order would let a request that inserts after the revoke still
    # see the old session key when it checks again.
    db = str(tmp_path / "cli.db")
    store = Store(db)
    store.create("alice", "Phone")
    key = store.session_key("alice", create=True)
    seen = []
    revoke_all = Store.revoke_all

    def spy(self, username):
        seen.append(Store(db).session_key(username) != key)
        return revoke_all(self, username)

    monkeypatch.setattr(Store, "revoke_all", spy)
    assert cli_main(["--db", db, "revoke-user", "alice"]) == 0
    assert seen == [True]


def test_cli_revoke_user_revokes_a_user_who_never_signed_in(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    store = Store(db)
    _, pw = store.create("alice", "Phone")  # as the CLI would; never signed in to the web
    assert store.session_key("alice") is None
    assert cli_main(["--db", db, "revoke-user", "alice"]) == 0
    assert "revoked 1 app password;" in capsys.readouterr().out
    assert not store.verify("alice", pw)


def test_cli_revoke_user_accepts_a_user_with_only_revoked_passwords(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    store = Store(db)
    entry, _ = store.create("alice", "Phone")  # never signed in to the web app
    store.revoke(entry.id)
    revoked_at = store.list("alice", include_revoked=True)[0].revoked_at
    assert cli_main(["--db", db, "revoke-user", "alice"]) == 0
    assert "revoked 0 app passwords" in capsys.readouterr().out
    assert store.list("alice", include_revoked=True)[0].revoked_at == revoked_at


def test_cli_revoke_user_signs_out_a_user_without_app_passwords(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    store = Store(db)
    key = store.session_key("alice", create=True)  # signed in once, no devices
    assert cli_main(["--db", db, "revoke-user", "alice"]) == 0
    assert "revoked 0 app passwords; web sessions signed out" in capsys.readouterr().out
    assert store.session_key("alice") != key
