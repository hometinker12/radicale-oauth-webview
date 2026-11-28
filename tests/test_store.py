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


@pytest.mark.parametrize("username", ["", "../etc", "a/b", "a b", ".hidden", "x" * 200])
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
