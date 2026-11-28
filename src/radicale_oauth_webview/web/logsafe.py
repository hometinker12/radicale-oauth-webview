"""Escaping for text that comes from a request and goes into a log line.

Kept apart from ``accesslog`` because that module imports gunicorn.
"""

from __future__ import annotations


def _escape(ch: str) -> str:
    n = ord(ch)
    if n < 0x100:
        return f"\\x{n:02x}"
    return f"\\u{n:04x}" if n < 0x10000 else f"\\U{n:08x}"


def log_safe(text: str) -> str:
    """``text`` with everything but printable ASCII, ``"`` and ``\\`` escaped."""
    return "".join(ch if " " <= ch <= "~" and ch not in '"\\' else _escape(ch)
                   for ch in text)
