import io
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing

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


def test_hidden_calendars_are_replaced_per_user(store):
    assert store.hidden_calendars("alice") == set()
    store.set_hidden_calendars("alice", {"a", "b"})
    store.set_hidden_calendars("bob", {"a"})
    store.set_hidden_calendars("alice", {"b", "c"})
    assert store.hidden_calendars("alice") == {"b", "c"}
    assert store.hidden_calendars("bob") == {"a"}
    store.set_hidden_calendars("alice", set())
    assert store.hidden_calendars("alice") == set()
    assert store.hidden_calendars("bob") == {"a"}


def test_hidden_calendars_are_replaced_all_or_nothing(store):
    store.set_hidden_calendars("alice", {"a"})
    c = sqlite3.connect(store.path)
    try:
        with c:  # the new row is refused, after the old ones were deleted
            c.execute("CREATE TRIGGER refuse BEFORE INSERT ON hidden_calendars"
                      " BEGIN SELECT RAISE(ABORT, 'refused'); END")
    finally:
        c.close()
    with pytest.raises(sqlite3.IntegrityError, match="refused"):
        store.set_hidden_calendars("alice", {"b"})
    assert store.hidden_calendars("alice") == {"a"}


def test_last_used_throttled(store, monkeypatch):
    _, pw = store.create("alice", "Phone")
    now = [1_000_000]
    monkeypatch.setattr(store_mod.time, "time", lambda: now[0])
    store.mark_used(store.verify("alice", pw))
    assert store.list("alice")[0].last_used_at == 1_000_000
    now[0] += 10
    store.mark_used(store.verify("alice", pw))
    assert store.list("alice")[0].last_used_at == 1_000_000
    now[0] += store_mod.LAST_USED_RESOLUTION
    store.mark_used(store.verify("alice", pw))
    assert store.list("alice")[0].last_used_at == now[0]


def test_verify_does_not_write(store):
    entry, pw = store.create("alice", "Phone")
    assert store.verify("alice", pw) == entry.id
    assert store.list("alice")[0].last_used_at is None


def test_mark_used_leaves_a_revoked_password_alone(store):
    # A password revoked between verify() and mark_used().
    entry, _ = store.create("alice", "Phone")
    store.revoke(entry.id)
    store.mark_used(entry.id)
    assert store.list("alice", include_revoked=True)[0].last_used_at is None


def test_mark_used_ignores_an_unknown_id(store):
    # Such as a row prune_revoked() deleted after verify() returned its id.
    store.create("alice", "Phone")
    store.mark_used("no-such-id")
    assert store.list("alice")[0].last_used_at is None


@pytest.mark.parametrize("username", ["", "../etc", "a/b", "a b", ".hidden", "x" * 200,
                                      "alice\n", "alice\r\n", "\nalice",
                                      "alice@", "a@b@c", "alice@example.com@"])
def test_rejects_bad_usernames(store, username):
    with pytest.raises(ValueError):
        store.create(username, "Phone")


@pytest.mark.parametrize("username", ["alice", "alice@example.com",
                                      "a.b_c-d+e@example.org", "a" * 128, "A1"])
def test_accepts_valid_usernames(store, username):
    assert store_mod.valid_username(username)
    assert store.create(username, "Phone")[0].username == username


@pytest.mark.parametrize("label", ["", "   ", "x" * 65, "\x1b\x07", "\u202e"])
def test_rejects_bad_labels(store, label):
    with pytest.raises(ValueError):
        store.create("alice", label)
    assert store.list("alice") == []


@pytest.mark.parametrize("label, stored", [
    ("  Work\t laptop\n", "Work laptop"),  # whitespace collapses, as before
    ("Work\tlaptop", "Work laptop"),  # a tab or newline still separates words
    ("Work\nlaptop", "Work laptop"),
    ("Phone\x1b]0;owned\x07", "Phone]0;owned"),  # terminal escape sequence
    ("Pho\x00ne\x7f", "Phone"),  # NUL and DEL
    ("Tablet \x9b31m", "Tablet 31m"),  # C1 control (one-byte CSI)
    ("T\u00e9l\u00e9phone \U0001f4f1", "T\u00e9l\u00e9phone \U0001f4f1"),  # kept
    ("\U0001f469\u200d\U0001f4bb", "\U0001f469\u200d\U0001f4bb"),  # ZWJ emoji kept
    ("a \x1b b", "a b"),  # no double space where a control was
    ("\x1b Phone", "Phone"),  # nor a leading one
    ("x" * 64 + "\x1b", "x" * 64),  # the length limit applies after cleaning
    ("  " + "x" * 64 + "  ", "x" * 64),
])
def test_label_control_characters_are_dropped(store, label, stored):
    entry, _ = store.create("alice", label)
    assert entry.label == stored
    assert [e.label for e in store.list("alice")] == [stored]


# Every C0 and C1 control and DEL, listed by code point rather than taken from
# unicodedata so the test doesn't share the code's view of them. The whitespace
# ones separate words; the rest are dropped.
_WHITESPACE_CONTROLS = "\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f\x85"


@pytest.mark.parametrize("control", [chr(c) for c in [*range(0x20), *range(0x7f, 0xa0)]])
def test_label_every_control_character_is_handled(store, control):
    entry, _ = store.create("alice", f"Ph{control}one")
    stored = "Ph one" if control in _WHITESPACE_CONTROLS else "Phone"
    assert entry.label == stored
    assert [e.label for e in store.list("alice")] == [stored]


# Every bidi control (UAX #9), which changes how the text around it is shown,
# listed here rather than taken from the store so that one missing there fails.
@pytest.mark.parametrize("control", "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
                                    "\u2066\u2067\u2068\u2069")
def test_label_bidi_controls_are_dropped(store, control):
    entry, _ = store.create("alice", f"Ph{control}one")
    assert entry.label == "Phone"
    assert [e.label for e in store.list("alice")] == ["Phone"]


def test_active_app_passwords_per_user_are_capped(store):
    limit = store_mod.MAX_APP_PASSWORDS
    entries = [store.create("alice", f"Device {n}")[0] for n in range(limit)]
    with pytest.raises(ValueError, match="revoke one"):
        store.create("alice", "One too many")
    assert len(store.list("alice")) == limit
    store.create("bob", "Phone")  # the limit is per user
    store.revoke(entries[0].id)  # revoked ones don't count
    entry, pw = store.create("alice", "Replacement")
    assert store.verify("alice", pw)
    assert len(store.list("alice")) == limit


def test_app_password_cap_holds_for_concurrent_creates(tmp_path, monkeypatch):
    # Two creates for the last free slot, each on its own connection as from two
    # processes. digest() runs after the count and before the insert; holding it until
    # the other create gets there too (the barrier waits up to a second) would line both
    # up between the count and the insert, so without the write lock both would insert.
    monkeypatch.setattr(store_mod, "MAX_APP_PASSWORDS", 1)
    path = str(tmp_path / "apppass.db")
    Store(path)
    barrier = threading.Barrier(2, timeout=1)
    real_digest = store_mod.digest
    hashed = []

    def digest_after_both_counted(password):
        hashed.append(password)
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass  # the other create is waiting for the write lock (or was slow to start)
        return real_digest(password)

    monkeypatch.setattr(store_mod, "digest", digest_after_both_counted)
    results = []

    def create():
        try:
            Store(path).create("alice", "Phone")
            results.append("ok")
        except ValueError:
            results.append("refused")

    threads = [threading.Thread(target=create) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["ok", "refused"]
    assert len(Store(path).list("alice")) == 1
    # The refused create stopped at the count. If hashing moves before the count,
    # this fails, since the barrier would then no longer sit between count and insert.
    assert len(hashed) == 1


def _clock(monkeypatch, now=1_800_000_000):
    """Freeze the store's clock; change the item to move it."""
    clock = [now]
    monkeypatch.setattr(store_mod.time, "time", lambda: clock[0])
    return clock


def test_expiring_password_works_until_its_expiry(store, monkeypatch):
    clock = _clock(monkeypatch)
    guest, pw = store.create("alice", "Guest", 30)
    phone, forever = store.create("alice", "Phone")
    assert guest.expires_at == clock[0] + 30 * 86400
    assert phone.expires_at is None
    assert {e.label: e.expires_at for e in store.list("alice")} == {
        "Guest": guest.expires_at, "Phone": None}
    clock[0] = guest.expires_at - 1
    assert store.verify("alice", pw) == guest.id
    assert store.verify("alice", pw.replace("-", "").upper()) == guest.id
    assert store.verify("bob", pw) is None
    assert {e.label: e.expired for e in store.list("alice")} == {"Guest": False, "Phone": False}
    for now in (guest.expires_at, guest.expires_at + 1):
        clock[0] = now
        assert store.verify("alice", pw) is None
        assert store.verify("alice", forever) == phone.id
        # Still listed, so that it can be revoked.
        assert {e.label: e.expired for e in store.list("alice")} == {
            "Guest": True, "Phone": False}
    clock[0] += 100 * 365 * 86400
    assert store.verify("alice", forever) == phone.id


@pytest.mark.parametrize("days", [1, 36500])
def test_accepts_the_shortest_and_longest_expiry(store, monkeypatch, days):
    clock = _clock(monkeypatch)
    entry, pw = store.create("alice", "Phone", days)
    assert store.list("alice")[0].expires_at == clock[0] + days * 86400
    assert store.verify("alice", pw) == entry.id


@pytest.mark.parametrize("days", [0, -1, 36501, 10 ** 30])
def test_rejects_an_expiry_out_of_range(store, days):
    with pytest.raises(ValueError, match="expiry must be 1-36500 days"):
        store.create("alice", "Phone", days)
    assert store.list("alice", include_revoked=True) == []


def test_expired_passwords_do_not_count_towards_the_cap(store, monkeypatch):
    clock = _clock(monkeypatch)
    limit = store_mod.MAX_APP_PASSWORDS
    for n in range(limit):
        store.create("alice", f"Guest {n}", 1)
    with pytest.raises(ValueError, match="revoke one"):
        store.create("alice", "One too many")
    clock[0] += 86400  # all of them expire
    store.create("alice", "Phone")
    for n in range(limit - 1):
        store.create("alice", f"Later {n}", 1)  # not yet expired, so they count
    with pytest.raises(ValueError, match="revoke one"):
        store.create("alice", "One too many")
    assert len(store.list("alice")) == 2 * limit  # expired ones are still listed


def test_revoke_all_includes_expired_passwords(store, monkeypatch):
    clock = _clock(monkeypatch)
    store.create("alice", "Guest", 1)
    store.create("alice", "Phone")
    clock[0] += 2 * 86400
    assert store.revoke_all("alice") == 2
    assert store.list("alice") == []


def test_expiring_password_is_refused_by_the_lookup_from_before_expiry(store, tmp_path):
    # An image from before expiry runs this against a database a newer one wrote.
    _, pw = store.create("alice", "Guest", 30)
    _, forever = store.create("alice", "Phone")
    with closing(sqlite3.connect(tmp_path / "apppass.db")) as c:
        phone_hash, = c.execute("SELECT hash FROM app_passwords"
                                " WHERE label = 'Phone'").fetchone()

        def old_lookup(typed):
            return c.execute("SELECT label FROM app_passwords"
                             " WHERE hash = ? AND revoked_at IS NULL",
                             (store_mod.digest(typed),)).fetchone()

        for typed in (pw, pw.upper(), "EXP:" + pw, "exp:" + pw):
            assert old_lookup(typed) is None
        assert old_lookup(forever) == ("Phone",)  # one without an expiry still works there
    assert phone_hash == store_mod.digest(forever)


def test_read_only_password_has_read_access_and_does_not_verify(store):
    ro, ro_pw = store.create("alice", "Display", read_only=True)
    full, full_pw = store.create("alice", "Phone")
    assert (ro.read_only, full.read_only) == (True, False)
    assert {e.label: e.read_only for e in store.list("alice")} == {
        "Display": True, "Phone": False}
    assert store.access("alice", ro_pw) == (ro.id, True)
    assert store.access("alice", ro_pw.replace("-", "").upper()) == (ro.id, True)
    assert store.access("alice", full_pw) == (full.id, False)
    # verify() is for callers that don't limit what a login may do.
    assert store.verify("alice", ro_pw) is None
    assert store.verify("alice", full_pw) == full.id
    assert store.access("bob", ro_pw) is None
    assert store.access("alice", "nope") is None
    assert store.access("alice", "") is None
    assert store.revoke(ro.id)
    assert store.access("alice", ro_pw) is None


def test_read_only_password_can_expire(store, monkeypatch):
    clock = _clock(monkeypatch)
    entry, pw = store.create("alice", "Guest", 30, read_only=True)
    assert entry.expires_at == clock[0] + 30 * 86400
    clock[0] = entry.expires_at - 1
    assert store.access("alice", pw) == (entry.id, True)
    clock[0] = entry.expires_at
    assert store.access("alice", pw) is None


@pytest.mark.parametrize("days", [None, 30])
def test_read_only_password_is_refused_by_the_older_lookups(store, tmp_path, days):
    # An older image runs one of these against a database a newer one wrote, and
    # would let what it finds write.
    _, pw = store.create("alice", "Display", days, read_only=True)
    with closing(sqlite3.connect(tmp_path / "apppass.db")) as c:
        for typed in (pw, pw.upper(), "RO:" + pw, "ro:" + pw):
            for hashes in ((store_mod.digest(typed),),
                           (store_mod.digest(typed), store_mod._expiring_digest(typed))):
                marks = ", ".join("?" * len(hashes))
                assert c.execute("SELECT label FROM app_passwords"
                                 f" WHERE hash IN ({marks})", hashes).fetchone() is None


@pytest.mark.parametrize("read_only, column", [(True, 0), (False, 1), (False, -1)])
def test_either_mark_makes_a_password_read_only(store, tmp_path, read_only, column):
    entry, pw = store.create("alice", "Phone", read_only=read_only)
    with closing(sqlite3.connect(tmp_path / "apppass.db")) as c, c:
        c.execute("UPDATE app_passwords SET read_only = ?", (column,))
    assert store.access("alice", pw) == (entry.id, True)
    assert store.verify("alice", pw) is None


def test_clear_last_used_shows_one_password_as_never_used(store):
    first, _ = store.create("alice", "Phone")
    second, _ = store.create("alice", "Tablet")
    store.mark_used(first.id)
    store.mark_used(second.id)
    store.clear_last_used(first.id)
    used = {e.label: e.last_used_at for e in store.list("alice")}
    assert used["Phone"] is None and used["Tablet"] is not None


def test_opening_waits_while_another_process_writes_a_database_not_yet_in_wal_mode(tmp_path):
    path = str(tmp_path / "apppass.db")
    other = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")  # another process is writing the new database
    release = threading.Timer(0.5, other.execute, ["COMMIT"])
    release.start()
    try:
        _, pw = Store(path).create("alice", "Phone")
        assert Store(path).verify("alice", pw)
    finally:
        release.join()
        other.close()


def test_opening_gives_up_when_the_write_lock_outlasts_the_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(store_mod, "BUSY_TIMEOUT", 0.2)
    path = str(tmp_path / "apppass.db")
    other = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")
    # Ends a wait that has no limit, so that it fails this test instead of hanging it.
    release = threading.Timer(5, other.execute, ["COMMIT"])
    release.start()
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            Store(path)
    finally:
        release.cancel()
        release.join()
        other.close()


def test_enabling_wal_reports_an_error_other_than_a_lock_at_once(tmp_path, monkeypatch):
    path = tmp_path / "apppass.db"
    new = sqlite3.connect(str(path))
    new.execute("CREATE TABLE t (x)")  # a database that is not in WAL mode yet
    new.close()
    monkeypatch.setattr(store_mod.time, "sleep", lambda s: pytest.fail("retried"))
    readonly = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            store_mod._enable_wal(readonly)
    finally:
        readonly.close()


def _schema(path):
    """The database's user_version and every table and index it declares."""
    c = sqlite3.connect(path)
    try:
        version = c.execute("PRAGMA user_version").fetchone()[0]
        objects = sorted(tuple(row) for row in c.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"))
    finally:
        c.close()
    return version, objects


def test_new_database_is_at_the_latest_version(tmp_path):
    path = str(tmp_path / "apppass.db")
    Store(path)
    version, objects = _schema(path)
    assert version == len(store_mod.MIGRATIONS)
    assert {"app_passwords", "idx_app_passwords_username", "user_settings",
            "web_sessions", "hidden_calendars"} <= {name for _, name, _ in objects}
    Store(path)
    assert _schema(path) == (version, objects)


# The schema as it was before it was versioned, so user_version is 0.
_UNVERSIONED_SCHEMA = """
CREATE TABLE IF NOT EXISTS app_passwords (
    id           TEXT PRIMARY KEY,
    username     TEXT NOT NULL,
    label        TEXT NOT NULL,
    hash         TEXT NOT NULL UNIQUE,
    created_at   INTEGER NOT NULL,
    last_used_at INTEGER,
    revoked_at   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_app_passwords_username
    ON app_passwords(username);
CREATE TABLE IF NOT EXISTS user_settings (
    username   TEXT PRIMARY KEY,
    timezone   TEXT,
    week_start INTEGER NOT NULL DEFAULT 6,
    clock24    INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS web_sessions (
    username TEXT PRIMARY KEY,
    key      TEXT NOT NULL
);
"""


def test_unversioned_database_keeps_its_rows(tmp_path):
    path = str(tmp_path / "apppass.db")
    password = "abcd-efgh-jkmn-pqrs-tuvw-xyz2"
    old = sqlite3.connect(path)
    try:
        old.executescript(_UNVERSIONED_SCHEMA)
        with old:
            old.execute("INSERT INTO app_passwords (id, username, label, hash, created_at)"
                        " VALUES ('a1', 'alice', 'Phone', ?, 1)",
                        (store_mod.digest(password),))
            old.execute("INSERT INTO user_settings VALUES ('alice', 'Europe/Paris', 0, 1)")
            old.execute("INSERT INTO web_sessions VALUES ('alice', 'old-key')")
    finally:
        old.close()
    store = Store(path)
    assert _schema(path)[0] == len(store_mod.MIGRATIONS)
    assert store.verify("alice", password) == "a1"
    assert [(e.id, e.label, e.created_at) for e in store.list()] == [("a1", "Phone", 1)]
    assert store.get_settings("alice") == store_mod.UserSettings("Europe/Paris", 0, True)
    assert store.session_key("alice") == "old-key"


def test_database_from_before_expiry_is_migrated(tmp_path):
    path = str(tmp_path / "apppass.db")
    password = "abcd-efgh-jkmn-pqrs-tuvw-xyz2"
    with closing(sqlite3.connect(path)) as old:
        old.executescript(_UNVERSIONED_SCHEMA)
        with old:
            old.execute("INSERT INTO app_passwords (id, username, label, hash, created_at)"
                        " VALUES ('a1', 'alice', 'Phone', ?, 1)",
                        (store_mod.digest(password),))
            old.execute("PRAGMA user_version = 1")  # versioned, without expires_at
    store = Store(path)
    assert _schema(path)[0] == len(store_mod.MIGRATIONS)
    assert store.verify("alice", password) == "a1"
    assert [(e.id, e.expires_at, e.expired) for e in store.list()] == [("a1", None, False)]
    _, guest = store.create("alice", "Guest", 1)
    assert store.verify("alice", guest)


def test_database_from_before_read_only_is_migrated(tmp_path):
    path = str(tmp_path / "apppass.db")
    password = "abcd-efgh-jkmn-pqrs-tuvw-xyz2"
    with closing(sqlite3.connect(path)) as old:
        old.executescript(_UNVERSIONED_SCHEMA)
        with old:
            old.execute("ALTER TABLE app_passwords ADD COLUMN expires_at INTEGER")
            old.execute("INSERT INTO app_passwords (id, username, label, hash, created_at)"
                        " VALUES ('a1', 'alice', 'Phone', ?, 1)",
                        (store_mod.digest(password),))
            old.execute("PRAGMA user_version = 2")  # expiry, no read_only
    store = Store(path)
    assert _schema(path)[0] == len(store_mod.MIGRATIONS)
    assert store.access("alice", password) == ("a1", False)
    assert [(e.id, e.read_only) for e in store.list()] == [("a1", False)]
    entry, ro = store.create("alice", "Display", read_only=True)
    assert store.access("alice", ro) == (entry.id, True)


def test_version_1_database_gets_hidden_calendars(tmp_path, monkeypatch):
    path = str(tmp_path / "apppass.db")
    saved = store_mod.UserSettings("Europe/Paris", 0, True)
    with monkeypatch.context() as m:
        m.setattr(store_mod, "MIGRATIONS", store_mod.MIGRATIONS[:1])
        Store(path).save_settings("alice", saved)
    assert _schema(path)[0] == 1
    store = Store(path)
    assert _schema(path)[0] == len(store_mod.MIGRATIONS)
    store.set_hidden_calendars("alice", {"a"})
    assert store.hidden_calendars("alice") == {"a"}
    assert store.get_settings("alice") == saved


def test_second_start_takes_no_write_lock(tmp_path):
    path = str(tmp_path / "apppass.db")
    Store(path)
    other = sqlite3.connect(path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        Store(path)  # waiting for the lock would raise after BUSY_TIMEOUT
        assert time.monotonic() - start < 5
    finally:
        other.close()


def test_failing_migration_is_rolled_back(tmp_path, monkeypatch):
    path = str(tmp_path / "apppass.db")
    Store(path)
    before = _schema(path)
    monkeypatch.setattr(store_mod, "MIGRATIONS", store_mod.MIGRATIONS + (
        ("CREATE TABLE extra (x)",),
        ("CREATE TABLE more (x)", "NOT SQL")))
    with pytest.raises(sqlite3.OperationalError, match="syntax error"):
        Store(path)
    assert _schema(path) == before  # neither the new tables nor a new version
    new = str(tmp_path / "new.db")
    with pytest.raises(sqlite3.OperationalError, match="syntax error"):
        Store(new)
    assert _schema(new) == (0, [])


def test_newer_database_is_left_alone(tmp_path):
    path = str(tmp_path / "apppass.db")
    Store(path)
    c = sqlite3.connect(path)
    try:
        with c:
            c.execute("ALTER TABLE app_passwords ADD COLUMN later TEXT")
            c.execute("PRAGMA user_version = 99")
    finally:
        c.close()
    before = _schema(path)
    store = Store(path)
    _, pw = store.create("alice", "Phone")
    assert store.verify("alice", pw)
    assert _schema(path) == before


def _start_processes(code, path, count):
    """Start `count` processes running `code` with `path` as their argument."""
    # They import the same copy of the package as this process does.
    src = os.path.dirname(os.path.dirname(store_mod.__file__))
    env = dict(os.environ, PYTHONPATH=src)
    return [subprocess.Popen([sys.executable, "-c", code, path], env=env,
                             stderr=subprocess.PIPE)
            for _ in range(count)]


def _assert_all_succeed(processes):
    try:
        for p in processes:
            err = p.communicate(timeout=60)[1]
            assert p.returncode == 0, err.decode(errors="replace")
    finally:
        for p in processes:
            p.kill()  # does nothing to one that has finished


def test_processes_starting_together_apply_each_migration_once(tmp_path):
    path = str(tmp_path / "apppass.db")
    Store(path)
    # Adding a column twice is an error, so a second run of the migration shows.
    code = ("import sys, radicale_oauth_webview.store as s\n"
            "s.MIGRATIONS += (('ALTER TABLE app_passwords ADD COLUMN probe TEXT',),)\n"
            "s.Store(sys.argv[1])\n")
    other = sqlite3.connect(path, isolation_level=None)
    try:
        # While this holds the write lock, each process finds the migration missing
        # and then waits for the lock.
        other.execute("BEGIN IMMEDIATE")
        processes = _start_processes(code, path, 4)
        time.sleep(3)
        other.execute("COMMIT")
    finally:
        other.close()
    _assert_all_succeed(processes)
    assert _schema(path)[0] == len(store_mod.MIGRATIONS) + 1


def test_processes_starting_together_on_a_new_database(tmp_path):
    path = str(tmp_path / "apppass.db")
    code = "import sys, radicale_oauth_webview.store as s\ns.Store(sys.argv[1])\n"
    _assert_all_succeed(_start_processes(code, path, 6))
    assert _schema(path)[0] == len(store_mod.MIGRATIONS)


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


def test_cli_create_expires_days_and_list_show_the_expiry(tmp_path, monkeypatch, capsys):
    clock = _clock(monkeypatch)  # 2027-01-15 08:00 UTC
    db = str(tmp_path / "cli.db")
    assert cli_main(["--db", db, "create", "alice", "Guest", "--expires-days", "30"]) == 0
    out = capsys.readouterr().out
    assert "expires:  2027-02-14 08:00 UTC\n" in out
    pw = re.search(r"password: (\S+)", out).group(1)
    assert cli_main(["--db", db, "create", "alice", "Phone"]) == 0
    assert "expires:  never\n" in capsys.readouterr().out
    assert Store(db).verify("alice", pw)

    def listed():
        assert cli_main(["--db", db, "list"]) == 0
        return {line.split()[2]: line for line in capsys.readouterr().out.splitlines()}

    lines = listed()
    assert lines["Guest"].endswith("expires 2027-02-14 08:00  active")
    assert lines["Phone"].endswith("expires -  active")
    clock[0] += 30 * 86400
    lines = listed()
    assert lines["Guest"].endswith("expires 2027-02-14 08:00  expired")
    assert lines["Phone"].endswith("expires -  active")
    assert not Store(db).verify("alice", pw)
    guest = lines["Guest"].split()[0]
    assert cli_main(["--db", db, "revoke", guest]) == 0
    assert cli_main(["--db", db, "list", "--all"]) == 0
    assert "expires 2027-02-14 08:00  revoked" in capsys.readouterr().out


def test_cli_create_read_only_and_list_show_it(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    assert cli_main(["--db", db, "create", "alice", "Display", "--read-only"]) == 0
    out = capsys.readouterr().out
    assert "access:   read-only\n" in out
    assert "[rights] type = radicale_oauth_webview.rights" in out
    pw = re.search(r"password: (\S+)", out).group(1)
    assert Store(db).access("alice", pw)[1] is True
    assert cli_main(["--db", db, "create", "alice", "Phone"]) == 0
    assert "read-only" not in capsys.readouterr().out
    assert cli_main(["--db", db, "list"]) == 0
    lines = {line.split()[2]: line for line in capsys.readouterr().out.splitlines()}
    assert lines["Display"].endswith("expires -  active  ro")
    assert lines["Phone"].endswith("expires -  active")


@pytest.mark.parametrize("days", ["0", "-1", "36501"])
def test_cli_create_refuses_an_expiry_out_of_range(tmp_path, capsys, days):
    db = str(tmp_path / "cli.db")
    assert cli_main(["--db", db, "create", "alice", "Phone", "--expires-days", days]) == 2
    captured = capsys.readouterr()
    assert "error: expiry must be 1-36500 days" in captured.err
    assert captured.out == ""
    assert Store(db).list(include_revoked=True) == []


@pytest.mark.parametrize("days", ["soon", "1.5", ""])
def test_cli_create_refuses_an_expiry_that_is_not_a_number(tmp_path, capsys, days):
    db = str(tmp_path / "cli.db")
    with pytest.raises(SystemExit) as exc:
        cli_main(["--db", db, "create", "alice", "Phone", "--expires-days", days])
    assert exc.value.code == 2
    assert "argument --expires-days: invalid int value" in capsys.readouterr().err
    assert not os.path.exists(db)


def test_cli_create_refuses_uppercase_username_and_suggests_lowercase(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    assert cli_main(["--db", db, "create", "Alice", "Laptop"]) == 2
    captured = capsys.readouterr()
    assert "use alice" in captured.err
    assert "password:" not in captured.out
    assert Store(db).list(include_revoked=True) == []


def test_cli_create_reports_an_invalid_name_without_suggesting_a_lowercase_one(
        tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    # The Kelvin sign lowercases to ASCII "k", which would suggest another user's name.
    assert cli_main(["--db", db, "create", "Kate", "Laptop"]) == 2
    captured = capsys.readouterr()
    assert "invalid username" in captured.err
    assert "use " not in captured.err
    assert "password:" not in captured.out
    assert Store(db).list(include_revoked=True) == []


def test_cli_create_keep_case_stores_the_name_as_given(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    assert cli_main(["--db", db, "create", "--keep-case", "Alice", "Laptop"]) == 0
    pw = re.search(r"password: (\S+)", capsys.readouterr().out).group(1)
    assert Store(db).verify("Alice", pw)
    assert not Store(db).verify("alice", pw)


def test_cli_list_escapes_what_a_terminal_would_act_on(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    Store(db)
    # Rows as an older version could store them: the label and username weren't cleaned.
    rows = [("a1", "alice\n", "Phone\x1b]0;owned\x07"), ("b2", "bob", "Ph\u202eone \\x1b"),
            ("c3", "carol", "T\u00e9l\u00e9phone \U0001f4f1"),
            ("d4", "dave", "C1\x9b DEL\x7f ZW\u200b LS\u2028")]
    c = sqlite3.connect(db)
    try:
        with c:  # commits; the connection itself has to be closed separately
            c.executemany("INSERT INTO app_passwords (id, username, label, hash, created_at)"
                          " VALUES (?, ?, ?, ?, 0)", [(i, u, lbl, i) for i, u, lbl in rows])
    finally:
        c.close()
    assert cli_main(["--db", db, "list"]) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert len(lines) == 4  # the newline in a username doesn't start a new line
    assert "alice\\n" in out and "Phone\\x1b]0;owned\\x07" in out
    assert "Ph\\u202eone \\\\x1b" in out  # a typed backslash can't pass for an escape
    assert "T\u00e9l\u00e9phone \U0001f4f1" in out  # printable text is shown as it is
    assert "C1\\x9b DEL\\x7f ZW\\u200b LS\\u2028" in out  # C1, DEL, format, separator
    assert not any(not ch.isprintable() for line in lines for ch in line)


def test_cli_create_escapes_the_label_it_prints(tmp_path, capsys):
    # Cleaning keeps format characters such as a zero-width space, and backslashes.
    db = str(tmp_path / "cli.db")
    assert cli_main(["--db", db, "create", "alice", "Ph\u200bone \\x1b"]) == 0
    out = capsys.readouterr().out
    assert "label:    Ph\\u200bone \\\\x1b\n" in out
    assert Store(db).list("alice")[0].label == "Ph\u200bone \\x1b"  # stored as typed


# cp1252: output redirected to a file or pipe on Windows; ascii: PYTHONIOENCODING=ascii.
@pytest.mark.parametrize("encoding", ["cp1252", "ascii"])
def test_cli_create_prints_the_password_when_the_console_cannot_encode_the_label(
        tmp_path, monkeypatch, encoding):
    db = str(tmp_path / "cli.db")
    raw = io.BytesIO()
    console = io.TextIOWrapper(raw, encoding=encoding, newline="\n")
    monkeypatch.setattr(sys, "stdout", console)
    assert cli_main(["--db", db, "create", "alice", "Phone \U0001f4f1 é"]) == 0
    console.flush()
    out = raw.getvalue().decode(encoding)
    pw = re.search(r"password: (\S+)", out).group(1)
    assert Store(db).verify("alice", pw)
    assert "label:    Phone \\U0001f4f1 " in out
    assert Store(db).list("alice")[0].label == "Phone \U0001f4f1 é"


@pytest.mark.parametrize("argv, what", [
    (["create", "alice", "Phone \udcff"], "label"),
    (["create", "al\udcffice", "Phone"], "username"),
    (["revoke", "\udcff"], "id"),
    (["revoke-user", "al\udcffice"], "username"),
    (["delete-user", "al\udcffice", "--yes"], "username"),
    (["list", "al\udcffice"], "username"),
])
def test_cli_refuses_arguments_that_are_not_valid_text(tmp_path, capsys, argv, what):
    # What Python makes of argv bytes the locale's encoding can't decode on POSIX.
    db = str(tmp_path / "cli.db")
    assert cli_main(["--db", db] + argv) == 2
    captured = capsys.readouterr()
    assert f"error: the {what} is not valid" in captured.err
    assert captured.out == ""
    assert not os.path.exists(db)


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


def _set_revoked_at(db, entry_id, when):
    import sqlite3
    conn = sqlite3.connect(db)
    with conn:
        conn.execute("UPDATE app_passwords SET revoked_at = ? WHERE id = ?",
                     (when, entry_id))
    conn.close()


def _user_with_everything(store, username):
    """Two app passwords (one revoked), saved settings, two hidden calendars and a
    session key."""
    _, password = store.create(username, "Phone")
    old, _ = store.create(username, "Old phone")
    store.revoke(old.id)
    store.save_settings(username, store_mod.UserSettings("Europe/Paris", 0, True))
    store.set_hidden_calendars(username, {"a", "b"})
    return password, store.session_key(username, create=True)


_EVERYTHING = {"app_passwords": 2, "user_settings": 1, "hidden_calendars": 2,
               "web_sessions": 1}
_NOTHING = {"app_passwords": 0, "user_settings": 0, "hidden_calendars": 0,
            "web_sessions": 0}


def test_cli_delete_user(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    store = Store(db)
    alices, _ = _user_with_everything(store, "alice")
    bobs, bob_key = _user_with_everything(store, "bob")
    bob_entries = store.list("bob", include_revoked=True)
    assert cli_main(["--db", db, "delete-user", "alice", "--yes"]) == 0
    captured = capsys.readouterr()
    assert captured.out == (
        "deleted for alice:\n"
        "  app password entries: 2\n"
        "  display settings:     1\n"
        "  hidden calendars:     2\n"
        "  web session key:      1\n"
        "Calendars and address books are not deleted: they stay in"
        " data/collections/collection-root/alice/.\n")
    assert captured.err == ""
    assert store.user_rows("alice") == _NOTHING
    assert not store.verify("alice", alices)
    # bob is untouched.
    assert store.user_rows("bob") == _EVERYTHING
    assert store.list("bob", include_revoked=True) == bob_entries
    assert store.get_settings("bob") == store_mod.UserSettings("Europe/Paris", 0, True)
    assert store.hidden_calendars("bob") == {"a", "b"}
    assert store.session_key("bob") == bob_key
    assert store.verify("bob", bobs)


def test_cli_delete_user_without_yes_deletes_nothing(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    store = Store(db)
    password, key = _user_with_everything(store, "alice")
    entries = store.list("alice", include_revoked=True)
    assert cli_main(["--db", db, "delete-user", "alice"]) == 2
    captured = capsys.readouterr()
    assert captured.out.startswith("would delete for alice:\n"
                                   "  app password entries: 2\n"
                                   "  display settings:     1\n"
                                   "  hidden calendars:     2\n"
                                   "  web session key:      1\n")
    assert "data/collections/collection-root/alice/" in captured.out
    assert captured.err == "error: nothing was deleted; add --yes to delete\n"
    assert store.user_rows("alice") == _EVERYTHING
    assert store.list("alice", include_revoked=True) == entries
    assert store.get_settings("alice") == store_mod.UserSettings("Europe/Paris", 0, True)
    assert store.session_key("alice") == key
    assert store.verify("alice", password)


@pytest.mark.parametrize("yes", [[], ["--yes"]])
@pytest.mark.parametrize("username, code, error", [
    ("alcie", 1, "alcie has no app passwords and has never signed in"),
    ("Alice", 1, "Alice has no app passwords and has never signed in"),
    ("../x", 2, "invalid username"),
])
def test_cli_delete_user_refuses_an_unknown_or_invalid_name(
        tmp_path, capsys, username, code, error, yes):
    db = str(tmp_path / "cli.db")
    store = Store(db)
    password, key = _user_with_everything(store, "alice")
    assert cli_main(["--db", db, "delete-user", username] + yes) == code
    captured = capsys.readouterr()
    assert error in captured.err
    assert captured.out == ""
    assert store.user_rows("alice") == _EVERYTHING
    assert store.session_key("alice") == key
    assert store.verify("alice", password)


@pytest.mark.parametrize("left", ["web_sessions", "user_settings", "hidden_calendars",
                                  "app_passwords"])
def test_cli_delete_user_with_rows_in_only_one_table(tmp_path, left):
    db = str(tmp_path / "cli.db")
    store = Store(db)
    if left == "web_sessions":  # signed in and changed nothing
        store.session_key("alice", create=True)
    elif left == "user_settings":
        store.save_settings("alice", store_mod.UserSettings("Europe/Paris"))
    elif left == "hidden_calendars":
        store.set_hidden_calendars("alice", {"a"})
    else:  # created with the CLI, then revoked
        store.create("alice", "Phone")
        store.revoke_all("alice")
    assert cli_main(["--db", db, "delete-user", "alice", "--yes"]) == 0
    assert store.user_rows("alice") == _NOTHING


def test_delete_user_covers_every_table_with_a_username(tmp_path):
    db = str(tmp_path / "cli.db")
    Store(db)
    c = sqlite3.connect(db)
    try:
        tables = [name for name, in c.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")]
        per_user = {table for table in tables
                    if any(column[1] == "username"
                           for column in c.execute(f"PRAGMA table_info({table})"))}
    finally:
        c.close()
    # A migration that adds a table with a username column must add it to the tuple.
    assert per_user == set(Store._USER_TABLES)


def test_delete_user_is_all_or_nothing(tmp_path):
    db = str(tmp_path / "cli.db")
    store = Store(db)
    _user_with_everything(store, "alice")
    c = sqlite3.connect(db)
    try:
        with c:  # the last table refuses its delete
            c.execute("CREATE TRIGGER refuse BEFORE DELETE ON web_sessions"
                      " BEGIN SELECT RAISE(ABORT, 'refused'); END")
    finally:
        c.close()
    with pytest.raises(sqlite3.IntegrityError, match="refused"):
        store.delete_user("alice")
    assert store.user_rows("alice") == _EVERYTHING


def test_cli_prune_removes_only_old_revoked_rows(tmp_path, capsys):
    import time
    db = str(tmp_path / "cli.db")
    store = Store(db)
    old, _ = store.create("alice", "Old")
    recent, _ = store.create("alice", "Recent")
    active, active_pw = store.create("alice", "Active")
    other, _ = store.create("bob", "Other old")
    store.revoke(old.id)
    store.revoke(recent.id)
    store.revoke(other.id)
    now = int(time.time())
    _set_revoked_at(db, old.id, now - 31 * 86400)
    _set_revoked_at(db, other.id, now - 400 * 86400)
    _set_revoked_at(db, recent.id, now - 5 * 86400)
    assert cli_main(["--db", db, "prune", "--older-than", "30"]) == 0
    assert "removed 2 revoked or expired app passwords" in capsys.readouterr().out
    assert {e.id for e in store.list(include_revoked=True)} == {recent.id, active.id}
    assert store.verify("alice", active_pw)
    assert cli_main(["--db", db, "prune", "--older-than", "30"]) == 0
    assert "removed 0 revoked or expired app passwords" in capsys.readouterr().out
    assert len(store.list(include_revoked=True)) == 2


def test_cli_prune_cutoff_is_exact(tmp_path, monkeypatch, capsys):
    now = 1_800_000_000
    monkeypatch.setattr(store_mod.time, "time", lambda: now)
    db = str(tmp_path / "cli.db")
    store = Store(db)
    inside, _ = store.create("alice", "Inside")
    on_cutoff, _ = store.create("alice", "On cutoff")
    past, _ = store.create("alice", "Past")
    for e in (inside, on_cutoff, past):
        store.revoke(e.id)
    _set_revoked_at(db, inside.id, now - 30 * 86400 + 1)
    _set_revoked_at(db, on_cutoff.id, now - 30 * 86400)
    _set_revoked_at(db, past.id, now - 30 * 86400 - 1)
    assert cli_main(["--db", db, "prune", "--older-than", "30"]) == 0
    assert "removed 1 revoked or expired app password\n" in capsys.readouterr().out
    assert {e.id for e in store.list(include_revoked=True)} == {inside.id, on_cutoff.id}


def test_cli_prune_removes_passwords_expired_long_ago(tmp_path, monkeypatch, capsys):
    clock = _clock(monkeypatch)
    now = clock[0]
    db = str(tmp_path / "cli.db")
    store = Store(db)

    def created(label, age_days, expires_days=None):
        clock[0] = now - age_days * 86400
        entry = store.create("alice", label, expires_days)[0]
        clock[0] = now
        return entry

    created("Long expired", 100, 10)
    past = created("Just past", 31, 1)  # expiry moved to one second past the cutoff below
    on_cutoff = created("On cutoff", 31, 1)
    recent = created("Recently expired", 10, 5)
    created("Old, never expires", 1000)
    created("Old, still valid", 1000, 3650)
    revoked_late = created("Expired long ago, revoked now", 100, 10)
    store.revoke(revoked_late.id)
    with closing(sqlite3.connect(db)) as c, c:
        for entry, when in ((past, now - 30 * 86400 - 1), (on_cutoff, now - 30 * 86400)):
            c.execute("UPDATE app_passwords SET expires_at = ? WHERE id = ?", (when, entry.id))
    assert cli_main(["--db", db, "prune", "--older-than", "30"]) == 0
    assert "removed 3 revoked or expired app passwords" in capsys.readouterr().out
    assert sorted(e.label for e in store.list(include_revoked=True)) == [
        "Old, never expires", "Old, still valid", "On cutoff", "Recently expired"]
    assert recent.id in {e.id for e in store.list()}


@pytest.mark.parametrize("days", ["0", "-1"])
def test_cli_prune_refuses_days_below_one(tmp_path, capsys, days):
    import time
    db = str(tmp_path / "cli.db")
    store = Store(db)
    entry, _ = store.create("alice", "Old")
    store.revoke(entry.id)
    _set_revoked_at(db, entry.id, int(time.time()) - 400 * 86400)
    assert cli_main(["--db", db, "prune", "--older-than", days]) == 2
    assert "error:" in capsys.readouterr().err
    assert [e.id for e in store.list(include_revoked=True)] == [entry.id]


@pytest.mark.parametrize("argv", [["prune"], ["prune", "--older-than", "soon"]])
def test_cli_prune_refuses_a_missing_or_non_numeric_age(tmp_path, capsys, argv):
    db = str(tmp_path / "cli.db")
    store = Store(db)
    entry, _ = store.create("alice", "Old")
    store.revoke(entry.id)
    with pytest.raises(SystemExit) as exc:
        cli_main(["--db", db] + argv)
    assert exc.value.code == 2
    assert [e.id for e in store.list(include_revoked=True)] == [entry.id]


def test_cli_prune_accepts_an_absurdly_large_age(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    store = Store(db)
    entry, _ = store.create("alice", "Phone")
    store.revoke(entry.id)
    assert cli_main(["--db", db, "prune", "--older-than", "99999999999999999999"]) == 0
    assert "removed 0 revoked or expired app passwords" in capsys.readouterr().out
    assert [e.id for e in store.list(include_revoked=True)] == [entry.id]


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
