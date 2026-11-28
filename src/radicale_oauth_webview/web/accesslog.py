"""Gunicorn logger for the web image (``--logger-class``).

The default access log line has the whole request line, and the sign-in
callback's query string holds the OIDC authorization code. The ``%(U)s``
atom has no query, but gunicorn fills it from the percent-decoded path, and
its own escaping only covers double quotes, so ``/x%0a...`` could write a
newline into the access log, and the Referer or user agent a C1 control such
as NEL (U+0085) or CSI (U+009B). This logger sets ``%(U)s`` to the request
target as the client sent it (still percent-encoded) without its query, or
any ``user:password@`` of an absolute-form target, and escapes every
character of every atom that isn't printable ASCII, and the double quote and
the backslash, so an escape can't be faked either.

Gunicorn's atoms also hold every request header (the Cookie with the session,
Authorization), response and environ value, the query string and the request
line, and gunicorn passes them all as the log record's arguments. When a log
handler fails, ``logging`` prints the record's arguments to stderr. So only the
atoms the access log format names are kept.

``%(u)s`` is always ``-``. Gunicorn fills it from the part of a decoded
``Authorization: Basic`` header before its first colon, so a client that
sends a secret there, with or without a colon, would have it logged. The web
app signs users in with OIDC and never reads Basic credentials.

gunicorn 27 also quotes a request in three error log messages, matched here
by their text: "Error handling request" (a request that raised), "Invalid
request from ip=" (one it couldn't parse, whose error can quote the whole
request line, or the client's own malformed header line or value) and, at
debug level, "Ignored premature client disconnection" (with the unparsed
bytes, which can include headers). The first two are formatted with their
arguments, lose any ``user:password@`` after ``://`` and everything from
their first ``?`` on, and are escaped, so a backslash gunicorn's own ``%r`` added shows as ``\\x5c``; the third keeps
only its text, as does either of the others if formatting it fails. A
traceback that logging appends to a message is left as it is.
"""

from __future__ import annotations

import re

from gunicorn.glogging import Logger, SafeAtoms


def _escape(ch: str) -> str:
    n = ord(ch)
    if n < 0x100:
        return f"\\x{n:02x}"
    return f"\\u{n:04x}" if n < 0x10000 else f"\\U{n:08x}"


def log_safe(text: str) -> str:
    """``text`` with everything but printable ASCII, ``"`` and ``\\`` escaped."""
    return "".join(ch if " " <= ch <= "~" and ch not in '"\\' else _escape(ch)
                   for ch in text)


_USERINFO = re.compile(r"(?<=://)[^/?#@\s'\"]*@")


def without_query(uri: str) -> str:
    """``uri`` up to its first ``?``, without a ``user:password@`` after ``://``."""
    return _USERINFO.sub("", uri.split("?", 1)[0])


_FORMAT_KEY = re.compile(r"%\(([^)]*)\)")


def _format_keys(fmt: str) -> set[str]:
    """The atom names ``%(name)s`` in ``fmt`` (not an escaped ``%%(name)s``); ``{header}i`` names lowercased."""
    return {key.lower() if key.startswith("{") else key
            for key in _FORMAT_KEY.findall(fmt.replace("%%", ""))}


_CUT_AT_QUERY = ("Error handling request", "Invalid request from ip=")
_TEXT_ONLY = ("Ignored premature client disconnection",)


def _redacted(msg, args):
    """``msg % args`` for a message that quotes a request, made safe to log."""
    if not isinstance(msg, str):
        return msg, args
    if msg.startswith(_TEXT_ONLY):
        return next(p for p in _TEXT_ONLY if msg.startswith(p)), ()
    if not msg.startswith(_CUT_AT_QUERY):
        return msg, args
    try:
        text = msg % args if args else msg
    except Exception:
        # Logging itself would report a bad format and carry on; raising here
        # would end the worker instead.
        return next(p for p in _CUT_AT_QUERY if msg.startswith(p)), ()
    head, query, _ = _USERINFO.sub("", text).partition("?")
    return log_safe(head + ("?(rest not logged)" if query else "")), ()


class EscapedAtoms(SafeAtoms):
    def __init__(self, atoms):
        # Not SafeAtoms.__init__: its \" would be escaped again here.
        dict.__init__(self)
        for key, value in atoms.items():
            self[key] = log_safe(value) if isinstance(value, str) else value


class AccessLogger(Logger):
    atoms_wrapper_class = EscapedAtoms

    def atoms(self, resp, req, environ, request_time):
        atoms = super().atoms(resp, req, environ, request_time)
        atoms["u"] = "-"
        atoms["U"] = without_query(environ.get("RAW_URI") or "-")
        used = _format_keys(self.cfg.access_log_format)
        return {key: value for key, value in atoms.items() if key in used}

    # Every error log method, so the messages above are caught whichever one
    # a gunicorn version logs them with.
    def critical(self, msg, *args, **kwargs):
        msg, args = _redacted(msg, args)
        super().critical(msg, *args, **kwargs)

    def error(self, msg, *args, **kwargs):
        msg, args = _redacted(msg, args)
        super().error(msg, *args, **kwargs)

    def warning(self, msg, *args, **kwargs):
        msg, args = _redacted(msg, args)
        super().warning(msg, *args, **kwargs)

    def info(self, msg, *args, **kwargs):
        msg, args = _redacted(msg, args)
        super().info(msg, *args, **kwargs)

    def debug(self, msg, *args, **kwargs):
        msg, args = _redacted(msg, args)
        super().debug(msg, *args, **kwargs)

    def exception(self, msg, *args, **kwargs):
        msg, args = _redacted(msg, args)
        super().exception(msg, *args, **kwargs)

    def log(self, lvl, msg, *args, **kwargs):
        msg, args = _redacted(msg, args)
        super().log(lvl, msg, *args, **kwargs)
