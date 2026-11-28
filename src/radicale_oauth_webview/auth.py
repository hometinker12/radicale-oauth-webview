"""Radicale auth backend that accepts per-device app passwords.

Enable with::

    [auth]
    type = radicale_oauth_webview.auth

Settings come from environment variables, because Radicale rejects unknown
options in its config file:

    RADICALE_APPPASS_DB              SQLite path shared with the web app
    RADICALE_APPPASS_SERVICE_SECRET  optional; lets the web app act as a user
"""

import sqlite3

from radicale import auth
from radicale.log import logger

from radicale_oauth_webview import service
from radicale_oauth_webview.store import Store, valid_username


class Auth(auth.BaseAuth):
    def __init__(self, configuration) -> None:
        super().__init__(configuration)
        self._store = Store()
        self._service_secret = service.secret_from_env()
        logger.info("auth app password database: %s", self._store.path)
        logger.info("auth web app service credential: %s",
                    "enabled" if self._service_secret else "disabled")

    def _login(self, login: str, password: str) -> str:
        if not valid_username(login):
            return ""
        if password.startswith(service.PREFIX):
            return login if service.verify(self._service_secret, login, password) else ""
        try:
            ok = self._store.verify(login, password)
        except sqlite3.Error as e:
            logger.error("app password database error: %s", e)
            return ""
        return login if ok else ""
