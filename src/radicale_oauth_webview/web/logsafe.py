"""Escaping for text that comes from a request and goes into a log line.

Kept apart from ``accesslog`` because that module imports gunicorn.
"""

from __future__ import annotations

from typing import Optional


def _escape(ch: str) -> str:
    n = ord(ch)
    if n < 0x100:
        return f"\\x{n:02x}"
    return f"\\u{n:04x}" if n < 0x10000 else f"\\U{n:08x}"


def log_safe(text: str, max_len: Optional[int] = None) -> str:
    """``text`` with everything but printable ASCII, ``"`` and ``\\`` escaped.

    With ``max_len``, longer text is cut to that many characters before escaping and
    ``...`` is appended, so a huge value can't make a huge log line.
    """
    suffix = ""
    if max_len is not None and len(text) > max_len:
        text, suffix = text[:max_len], "..."
    return "".join(ch if " " <= ch <= "~" and ch not in '"\\' else _escape(ch)
                   for ch in text) + suffix
