"""Service credential the web app uses to talk to Radicale as a signed-in user.

The web app and the Radicale plugin share RADICALE_APPPASS_SERVICE_SECRET. The
password for user U is "svc1:" + HMAC-SHA256(secret, U), so it is bound to one
username, never stored, and never sent to the browser. App passwords cannot
collide with it because their alphabet has no ":".
"""

from __future__ import annotations

import hashlib
import hmac
import os
from typing import Optional

PREFIX = "svc1:"
MIN_SECRET_LEN = 32
_CONTEXT = b"radicale-apppass-service\0"


def secret_from_env() -> Optional[str]:
    secret = os.environ.get("RADICALE_APPPASS_SERVICE_SECRET", "").strip()
    if not secret:
        return None
    if len(secret) < MIN_SECRET_LEN:
        raise RuntimeError(
            f"RADICALE_APPPASS_SERVICE_SECRET must be at least {MIN_SECRET_LEN} characters")
    check_encodes_as_utf8(secret)
    return secret


def encodes_as_utf8(text: str) -> bool:
    """Whether `text` encodes as UTF-8, which hashing it in store.digest,
    service_password and verify, and Flask's session signing, need. A lone surrogate does not."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def check_encodes_as_utf8(secret: str) -> None:
    """Raise RuntimeError unless service_password can encode `secret`. On Linux
    os.environ holds a byte that is not UTF-8 as a lone surrogate."""
    if not encodes_as_utf8(secret):
        raise RuntimeError("RADICALE_APPPASS_SERVICE_SECRET must be valid UTF-8")


def service_password(secret: str, username: str) -> str:
    mac = hmac.new(secret.encode(), _CONTEXT + username.encode("utf-8"), hashlib.sha256)
    return PREFIX + mac.hexdigest()


def verify(secret: Optional[str], username: str, password: str) -> bool:
    if not secret or not password.startswith(PREFIX):
        return False
    return hmac.compare_digest(password.encode(), service_password(secret, username).encode())
