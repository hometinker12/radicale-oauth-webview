"""Radicale auth backend that accepts per-device app passwords.

Enable with::

    [auth]
    type = radicale_oauth_webview.auth

Settings come from environment variables, because Radicale rejects unknown
options in its config file:

    RADICALE_APPPASS_DB              SQLite path shared with the web app
    RADICALE_APPPASS_SERVICE_SECRET  optional; lets the web app act as a user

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


def _encodes_as_utf8(text):
    """Whether `text` encodes as UTF-8, which hashing it in store.digest and
    service.verify needs. Radicale decodes the credentials with the charset the
    client names in Content-Type, so one such as unicode_escape can put a lone
    surrogate in them."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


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

    def _login(self, login: str, password: str) -> str:
        start = time.monotonic()
        user = self._check(login, password)
        if not user:
            self._pad_failed_login(start)
        return user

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

    def _check(self, login: str, password: str) -> str:
        if not valid_username(login) or not _encodes_as_utf8(password):
            return ""
        if password.startswith(service.PREFIX):
            return login if service.verify(self._service_secret, login, password) else ""
        try:
            entry_id = self._store.verify(login, password)
        except sqlite3.Error as e:
            logger.error("app password database error: %s", e)
            return ""
        if entry_id is None:
            return ""
        try:
            self._store.mark_used(entry_id)
        except sqlite3.Error as e:
            # The password is right; failing to record its use doesn't change that.
            logger.warning("can't record the last use of an app password: %s", e)
        return login
