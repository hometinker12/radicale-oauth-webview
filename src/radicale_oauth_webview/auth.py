"""Radicale auth backend that accepts per-device app passwords.

Enable with::

    [auth]
    type = radicale_oauth_webview.auth

Settings come from environment variables, because Radicale rejects unknown
options in its config file:

    RADICALE_APPPASS_DB              SQLite path shared with the web app
    RADICALE_APPPASS_SERVICE_SECRET  optional; lets the web app act as a user

A read-only app password is accepted only if Radicale would keep it from writing: on
Radicale 3.9 or later, with ``[rights] type = radicale_oauth_webview.rights``,
``[group] type = none`` (the default; htgroup would replace the group that marks the
login) and ``[sharing] type = none`` (the default). Otherwise it is refused and an
error names the reason.

Failed logins are padded so that they take as long as the slowest failed login seen
so far, within ``[auth] failed_auth_delay_min`` and ``failed_auth_delay_max``, as
Radicale does for its own password backends. Radicale versions newer than 3.9.2 leave
this to third-party backends. The plugin reads those options and
``failed_auth_delay_learn_from_outliers`` when the installed Radicale has them, and
uses Radicale's defaults otherwise.
"""

import sqlite3
import threading
import time

from radicale import auth
from radicale.log import logger

from radicale_oauth_webview import service
from radicale_oauth_webview.rights import READ_ONLY_GROUP
from radicale_oauth_webview.store import Store, valid_username

# Radicale's defaults for these [auth] options, for versions that don't have them.
FAILED_DELAY_DEFAULTS = {
    "failed_auth_delay_min": 0.5,
    "failed_auth_delay_max": 3.0,
    "failed_auth_delay_learn_from_outliers": True,
}


def _auth_option(configuration, name):
    try:
        return configuration.get("auth", name)
    except KeyError:
        return FAILED_DELAY_DEFAULTS[name]


def _read_only_obstacle(configuration) -> str:
    """Why Radicale wouldn't keep a read-only login from writing, or "" if it would."""
    if not hasattr(auth.BaseAuth, "_login_ext_with_groups"):
        return "this Radicale is older than 3.9"
    if configuration.get("rights", "type") != "radicale_oauth_webview.rights":
        return "[rights] type isn't radicale_oauth_webview.rights"
    # htgroup replaces the login's groups, and a share has permissions of its own.
    for section in ("group", "sharing"):
        try:
            value = configuration.get(section, "type")
        except KeyError:
            # Renamed or moved, perhaps: then nothing says what it is set to.
            return f"this Radicale has no [{section}] type"
        if value != "none":
            return f"[{section}] type isn't none"
    return ""


class Auth(auth.BaseAuth):
    def __init__(self, configuration) -> None:
        super().__init__(configuration)
        self._failed_delay = float(_auth_option(configuration, "failed_auth_delay_min"))
        self._failed_delay_max = float(_auth_option(configuration, "failed_auth_delay_max"))
        self._learn_from_outliers = bool(
            _auth_option(configuration, "failed_auth_delay_learn_from_outliers"))
        self._failed_delay_lock = threading.Lock()
        self._store = Store()
        self._service_secret = service.secret_from_env()
        logger.info("auth app password database: %s", self._store.path)
        logger.info("auth web app service credential: %s",
                    "enabled" if self._service_secret else "disabled")
        self._read_only_obstacle = _read_only_obstacle(configuration)
        logger.info("auth read-only app passwords: %s",
                    f"refused, because {self._read_only_obstacle}"
                    if self._read_only_obstacle else "accepted")

    def _login(self, login: str, password: str) -> str:
        """For Radicale before 3.9. It takes no groups from a login, so one that a
        group should limit is refused here."""
        user, groups = self._login_ext_with_groups(login, password, None)
        return "" if groups else user

    def _login_ext_with_groups(self, login: str, password: str, context) -> tuple[str, set]:
        start = time.monotonic()
        user, groups = self._check(login, password)
        if not user:
            self._pad_failed_login(start)
        return user, groups

    def _pad_failed_login(self, start: float) -> None:
        """Make a failed login last as long as the slowest one so far, within bounds."""
        elapsed = time.monotonic() - start
        with self._failed_delay_lock:
            target = self._failed_delay
            if elapsed > target:
                if elapsed <= self._failed_delay_max:
                    self._failed_delay = elapsed
                elif self._learn_from_outliers:
                    self._failed_delay = self._failed_delay_max
                if self._failed_delay != target:
                    logger.debug("failed login padding raised: %.3f -> %.3f seconds",
                                 target, self._failed_delay)
        if target > elapsed:
            time.sleep(target - elapsed)

    def _check(self, login: str, password: str) -> tuple[str, set]:
        """(login, its groups) for a good password, ("", no groups) otherwise."""
        # Radicale decodes the credentials with the charset the client names in
        # Content-Type, so one such as unicode_escape can put a lone surrogate in them.
        if not valid_username(login) or not service.encodes_as_utf8(password):
            return "", set()
        if password.startswith(service.PREFIX):
            ok = service.verify(self._service_secret, login, password)
            return (login if ok else ""), set()
        try:
            found = self._store.access(login, password)
        except sqlite3.Error as e:
            logger.error("app password database error: %s", e)
            return "", set()
        if found is None:
            return "", set()
        entry_id, read_only = found
        if read_only and self._read_only_obstacle:
            logger.error("read-only app password of %r refused: %s", login,
                         self._read_only_obstacle)
            return "", set()
        try:
            self._store.mark_used(entry_id)
        except sqlite3.Error as e:
            # The password is right; failing to record its use doesn't change that.
            logger.warning("can't record the last use of an app password: %s", e)
        return login, {READ_ONLY_GROUP} if read_only else set()
