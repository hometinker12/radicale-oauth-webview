"""SQLite store for per-device app passwords, user settings and web session keys.

Shared by the Radicale auth plugin (access, mark_used) and the web app/CLI (create, list,
revoke; the web app also keeps settings, hidden calendars and session keys
here). App passwords are long random secrets generated here, so they are stored
as SHA-256 digests: a slow KDF (bcrypt/argon2) adds nothing against a ~119-bit
secret and would make every CalDAV request expensive.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import time
import unicodedata
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, Optional

DEFAULT_DB = "/var/lib/radicale/apppass/apppass.db"

# 31 symbols, no 0/o/1/l/i so passwords are easy to type on a phone.
ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
GROUPS = 6
GROUP_LEN = 4  # 24 symbols * log2(31) ~= 119 bits of entropy

BUSY_TIMEOUT = 10  # seconds to wait for another process's lock

# Only write last_used_at when it is older than this (CalDAV sync is chatty).
LAST_USED_RESOLUTION = 300
# A login waits for that write, so give up soon when another process holds the lock.
MARK_USED_TIMEOUT = 0.25

USERNAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}")
MAX_LABEL_LEN = 64
# App passwords per user that are neither revoked nor expired; one per device is
# plenty, and it bounds how many one signed-in session can have working at once.
MAX_APP_PASSWORDS = 50
MAX_EXPIRES_DAYS = 36500  # the longest life an expiring app password can be given
# Bidi controls change how the text around them is shown, so one label could pass
# for another.
_BIDI_CONTROLS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
                           "\u2066\u2067\u2068\u2069")

# The schema as a list of migrations, each a tuple of statements. PRAGMA user_version
# holds how many of them a database has had. 0 is a new database, and also every one
# made before the schema was versioned, so the first migration must be safe to run on
# those. A migration may only add (tables, indexes that aren't unique, columns that are
# nullable or have a default), so that an older image keeps working on a newer database
# after a rollback.
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """
        CREATE TABLE IF NOT EXISTS app_passwords (
            id           TEXT PRIMARY KEY,
            username     TEXT NOT NULL,
            label        TEXT NOT NULL,
            hash         TEXT NOT NULL UNIQUE,
            created_at   INTEGER NOT NULL,
            last_used_at INTEGER,
            revoked_at   INTEGER
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_app_passwords_username
            ON app_passwords(username)
        """,
        """
        CREATE TABLE IF NOT EXISTS user_settings (
            username   TEXT PRIMARY KEY,
            timezone   TEXT,
            week_start INTEGER NOT NULL DEFAULT 6,
            clock24    INTEGER NOT NULL DEFAULT 0
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS web_sessions (
            username TEXT PRIMARY KEY,
            key      TEXT NOT NULL
        )
        """,
    ),
    # Seconds since the epoch; NULL means the password never expires.
    ("ALTER TABLE app_passwords ADD COLUMN expires_at INTEGER",),
    # 1 for a password that may read but not write.
    ("ALTER TABLE app_passwords ADD COLUMN read_only INTEGER NOT NULL DEFAULT 0",),
    (
        """
        CREATE TABLE IF NOT EXISTS hidden_calendars (
            username      TEXT NOT NULL,
            collection_id TEXT NOT NULL,
            PRIMARY KEY (username, collection_id)
        )
        """,
    ),
)


def db_path() -> str:
    return os.environ.get("RADICALE_APPPASS_DB", DEFAULT_DB)


def normalize(password: str) -> str:
    """Ignore dashes, spaces and case so users can type it either way."""
    return password.replace("-", "").replace(" ", "").lower()


def digest(password: str) -> str:
    return hashlib.sha256(normalize(password).encode("utf-8")).hexdigest()


def _expiring_digest(password: str) -> str:
    """What is stored for a password with an expiry.

    An image from before expiry only looks up digest(), and would accept the
    password for ever. normalize() lower-cases what was typed, so the capital
    prefix can't come out of digest(): such an image refuses the password.
    """
    return hashlib.sha256(("EXP:" + normalize(password)).encode("utf-8")).hexdigest()


def _read_only_digest(password: str) -> str:
    """What is stored for a read-only password, with or without an expiry.

    An older image looks up digest(), and one with expiry _expiring_digest() too, and
    would let the password write. Neither gives this, so such an image refuses it.
    """
    return hashlib.sha256(("RO:" + normalize(password)).encode("utf-8")).hexdigest()


def generate_password() -> str:
    chars = [secrets.choice(ALPHABET) for _ in range(GROUPS * GROUP_LEN)]
    return "-".join("".join(chars[i:i + GROUP_LEN])
                    for i in range(0, len(chars), GROUP_LEN))


def clean_label(label: str) -> str:
    """Collapse whitespace and drop control characters, which a terminal running
    the CLI would act on (escape sequences), and bidi controls, which can disguise
    a label."""
    kept = "".join(ch for ch in " ".join(label.split())
                   if unicodedata.category(ch) != "Cc" and ch not in _BIDI_CONTROLS)
    return " ".join(kept.split())


def valid_username(username: str) -> bool:
    # fullmatch: with match() and "$", a trailing newline would pass.
    if USERNAME_RE.fullmatch(username) is None:
        return False
    # Radicale 3.9 treats "@" as the realm separator and refuses a login with
    # more than one or with one at the end, before strip_domain or the plugin
    # run, so such a user could never sign in.
    return username.count("@") <= 1 and not username.endswith("@")


def _enable_wal(c: sqlite3.Connection) -> None:
    """Switch the database to WAL mode, waiting for another process's write lock.

    While a database is not in WAL mode yet and another connection is writing to it,
    SQLite answers this statement "database is locked" at once, without the busy
    timeout, so processes starting together on a new database would fail.
    """
    deadline = time.monotonic() + BUSY_TIMEOUT
    while True:
        try:
            c.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as e:
            # By message: Python 3.10 has no e.sqlite_errorname.
            if "locked" not in str(e) or time.monotonic() > deadline:
                raise
            time.sleep(0.05)


def _schema_version(c: sqlite3.Connection) -> int:
    return c.execute("PRAGMA user_version").fetchone()[0]


def _migrate(c: sqlite3.Connection) -> None:
    """Apply the migrations the database lacks, in one transaction that the caller
    commits. A database at this version or a newer one is left alone.
    """
    if _schema_version(c) >= len(MIGRATIONS):
        return  # so a normal start takes no write lock
    # One statement at a time: running them as a script would commit this transaction.
    c.execute("BEGIN IMMEDIATE")
    # Read again under the write lock: another process may have migrated meanwhile.
    version = _schema_version(c)
    for number, statements in enumerate(MIGRATIONS[version:], version + 1):
        for statement in statements:
            c.execute(statement)
        c.execute(f"PRAGMA user_version = {number}")


@dataclass(frozen=True)
class AppPassword:
    id: str
    username: str
    label: str
    created_at: int
    last_used_at: Optional[int]
    revoked_at: Optional[int]
    expires_at: Optional[int] = None  # None = never
    read_only: bool = False

    @property
    def expired(self) -> bool:
        return self.expires_at is not None and self.expires_at <= int(time.time())

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "AppPassword":
        return cls(row["id"], row["username"], row["label"],
                   row["created_at"], row["last_used_at"], row["revoked_at"],
                   row["expires_at"], row["read_only"] != 0)


@dataclass(frozen=True)
class UserSettings:
    timezone: Optional[str] = None  # None = use the server default
    week_start: int = 6             # 0 = Monday ... 6 = Sunday
    clock24: bool = False


class Store:
    # Every table with rows that belong to a user; delete_user() empties them all.
    _USER_TABLES = ("app_passwords", "user_settings", "hidden_calendars", "web_sessions")

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path or db_path()
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with self._conn() as c:
            _enable_wal(c)
            _migrate(c)

    @contextmanager
    def _conn(self, timeout: float = BUSY_TIMEOUT) -> Iterator[sqlite3.Connection]:
        # One short-lived connection per operation: Radicale and gunicorn are
        # multi-threaded/multi-process and sqlite connections are not shared.
        c = sqlite3.connect(self.path, timeout=timeout)
        c.row_factory = sqlite3.Row
        try:
            c.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
            yield c
            c.commit()
        finally:
            c.close()

    def create(self, username: str, label: str, expires_days: Optional[int] = None,
               read_only: bool = False) -> tuple[AppPassword, str]:
        """A new app password; it stops working ``expires_days`` days from now, if given.
        A ``read_only`` one may read but not write."""
        if not valid_username(username):
            raise ValueError("invalid username")
        label = clean_label(label)
        if not label or len(label) > MAX_LABEL_LEN:
            raise ValueError(f"label must be 1-{MAX_LABEL_LEN} characters")
        if expires_days is not None and not 1 <= expires_days <= MAX_EXPIRES_DAYS:
            raise ValueError(f"expiry must be 1-{MAX_EXPIRES_DAYS} days")
        password = generate_password()
        now = int(time.time())
        expires_at = None if expires_days is None else now + expires_days * 86400
        entry = AppPassword(uuid.uuid4().hex, username, label, now, None, None, expires_at,
                            read_only)
        hash_of = (_read_only_digest if read_only
                   else digest if expires_at is None else _expiring_digest)
        with self._conn() as c:
            # Take the write lock before counting, so two requests at once can't
            # both pass the limit; raising here leaves without committing.
            c.execute("BEGIN IMMEDIATE")
            active = c.execute("SELECT COUNT(*) FROM app_passwords"
                               " WHERE username = ? AND revoked_at IS NULL"
                               " AND (expires_at IS NULL OR expires_at > ?)",
                               (username, now)).fetchone()[0]
            if active >= MAX_APP_PASSWORDS:
                raise ValueError(f"you already have {MAX_APP_PASSWORDS} app passwords;"
                                 " revoke one you no longer use first")
            c.execute(
                "INSERT INTO app_passwords"
                " (id, username, label, hash, created_at, expires_at, read_only)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (entry.id, entry.username, entry.label, hash_of(password),
                 entry.created_at, entry.expires_at, int(entry.read_only)))
        return entry, password

    def list(self, username: Optional[str] = None,
             include_revoked: bool = False) -> list[AppPassword]:
        """Newest first. Expired entries are listed, so that they can be revoked."""
        query = "SELECT * FROM app_passwords WHERE 1=1"
        params: list = []
        if username is not None:
            query += " AND username = ?"
            params.append(username)
        if not include_revoked:
            query += " AND revoked_at IS NULL"
        query += " ORDER BY created_at DESC"
        with self._conn() as c:
            return [AppPassword.from_row(r) for r in c.execute(query, params)]

    def revoke(self, entry_id: str, username: Optional[str] = None) -> bool:
        """Revoke by id; when ``username`` is given it must own the entry."""
        query = ("UPDATE app_passwords SET revoked_at = ?"
                 " WHERE id = ? AND revoked_at IS NULL")
        params: list = [int(time.time()), entry_id]
        if username is not None:
            query += " AND username = ?"
            params.append(username)
        with self._conn() as c:
            return c.execute(query, params).rowcount == 1

    def revoke_all(self, username: str) -> int:
        """Revoke all of the user's app passwords, expired ones too; returns how many."""
        with self._conn() as c:
            return c.execute("UPDATE app_passwords SET revoked_at = ?"
                             " WHERE username = ? AND revoked_at IS NULL",
                             (int(time.time()), username)).rowcount

    def prune_revoked(self, older_than_days: int) -> int:
        """Delete app passwords revoked or expired more than ``older_than_days``
        days ago; returns how many. Ones that still work are never touched, and
        the per-user limit counts only those."""
        if older_than_days < 1:
            raise ValueError("days must be at least 1")
        cutoff = int(time.time()) - older_than_days * 86400
        if cutoff < 0:
            return 0
        with self._conn() as c:
            # A NULL time is never less than the cutoff.
            return c.execute("DELETE FROM app_passwords"
                             " WHERE revoked_at < ? OR expires_at < ?",
                             (cutoff, cutoff)).rowcount

    def get_settings(self, username: str) -> UserSettings:
        with self._conn() as c:
            row = c.execute("SELECT * FROM user_settings WHERE username = ?",
                            (username,)).fetchone()
        if row is None:
            return UserSettings()
        return UserSettings(row["timezone"], row["week_start"], bool(row["clock24"]))

    def save_settings(self, username: str, settings: UserSettings) -> None:
        if settings.week_start not in range(7):
            raise ValueError("invalid week start")
        with self._conn() as c:
            c.execute(
                "INSERT INTO user_settings (username, timezone, week_start, clock24)"
                " VALUES (?, ?, ?, ?) ON CONFLICT(username) DO UPDATE SET"
                " timezone = excluded.timezone, week_start = excluded.week_start,"
                " clock24 = excluded.clock24",
                (username, settings.timezone, settings.week_start, int(settings.clock24)))

    def hidden_calendars(self, username: str) -> set[str]:
        """The ids of the calendars the user left out of the month and agenda views."""
        with self._conn() as c:
            return {row["collection_id"] for row in c.execute(
                "SELECT collection_id FROM hidden_calendars WHERE username = ?",
                (username,))}

    def set_hidden_calendars(self, username: str, collection_ids: set[str]) -> None:
        """Replace which of the user's calendars are hidden, in one transaction."""
        with self._conn() as c:
            c.execute("DELETE FROM hidden_calendars WHERE username = ?", (username,))
            c.executemany("INSERT INTO hidden_calendars (username, collection_id)"
                          " VALUES (?, ?)", [(username, cid) for cid in collection_ids])

    def session_key(self, username: str, create: bool = False) -> Optional[str]:
        """The key every web session of the user carries, or None if it has none.

        With ``create``, a user without one gets one. end_sessions() replaces
        it, which ends all of the user's web sessions at once.
        """
        with self._conn() as c:
            if create:
                c.execute("INSERT OR IGNORE INTO web_sessions (username, key) VALUES (?, ?)",
                          (username, secrets.token_urlsafe(32)))
            row = c.execute("SELECT key FROM web_sessions WHERE username = ?",
                            (username,)).fetchone()
        return row["key"] if row else None

    def end_sessions(self, username: str) -> None:
        """Give the user a new session key, ending all of their web sessions."""
        with self._conn() as c:
            c.execute("INSERT INTO web_sessions (username, key) VALUES (?, ?)"
                      " ON CONFLICT(username) DO UPDATE SET key = excluded.key",
                      (username, secrets.token_urlsafe(32)))

    def user_rows(self, username: str) -> dict[str, int]:
        """How many rows each table holds for the user, revoked app passwords included."""
        with self._conn() as c:
            return {table: c.execute(f"SELECT COUNT(*) FROM {table} WHERE username = ?",
                                     (username,)).fetchone()[0]
                    for table in self._USER_TABLES}

    def delete_user(self, username: str) -> dict[str, int]:
        """Delete all of the user's rows in one transaction; returns how many per table.

        Their app passwords stop working, and their web sessions end because the
        session key is gone.
        """
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            return {table: c.execute(f"DELETE FROM {table} WHERE username = ?",
                                     (username,)).rowcount
                    for table in self._USER_TABLES}

    def access(self, username: str, password: str) -> Optional[tuple[str, bool]]:
        """(id, read_only) of the user's app password that matches and is neither
        revoked nor expired, or None.

        Only reads, so another process's write lock doesn't hold up a login.
        mark_used() records the use.
        """
        if not username or not password:
            return None
        read_only_hash = _read_only_digest(password)
        with self._conn() as c:
            row = c.execute(
                "SELECT id, username, hash, read_only FROM app_passwords"
                " WHERE hash IN (?, ?, ?) AND revoked_at IS NULL"
                " AND (expires_at IS NULL OR expires_at > ?)",
                (digest(password), _expiring_digest(password), read_only_hash,
                 int(time.time()))).fetchone()
        if row is None or row["username"] != username:
            return None
        # Either mark is enough: in doubt, no writing.
        return row["id"], row["hash"] == read_only_hash or row["read_only"] != 0

    def verify(self, username: str, password: str) -> Optional[str]:
        """Like access(), but only the id of a password that may also write. A
        read-only one gives None, so a caller that knows nothing of those refuses it.
        """
        found = self.access(username, password)
        return None if found is None or found[1] else found[0]

    def clear_last_used(self, entry_id: str) -> None:
        """Show the password as never used, after the web app's own check of it."""
        with self._conn() as c:
            c.execute("UPDATE app_passwords SET last_used_at = NULL WHERE id = ?",
                      (entry_id,))

    def mark_used(self, entry_id: str) -> None:
        """Set last_used_at, unless it is recent or the password is revoked.

        Raises sqlite3.Error when it can't, such as while the database stays
        locked for MARK_USED_TIMEOUT.
        """
        now = int(time.time())
        with self._conn(timeout=MARK_USED_TIMEOUT) as c:
            # Read first: even an UPDATE that matches no row takes the write lock.
            row = c.execute("SELECT last_used_at FROM app_passwords WHERE id = ?",
                            (entry_id,)).fetchone()
            if row is None:
                return
            last = row["last_used_at"]
            if last is None or now - last >= LAST_USED_RESOLUTION:
                c.execute("UPDATE app_passwords SET last_used_at = ?"
                          " WHERE id = ? AND revoked_at IS NULL",
                          (now, entry_id))
