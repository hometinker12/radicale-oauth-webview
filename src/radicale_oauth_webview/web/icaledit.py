"""Edit a calendar item line by line (pure functions).

Parsing an item with a calendar library and serializing it again can change or
drop data the library does not understand. Here every content line is kept as it
was read, folds included, and only the lines of the named properties are
replaced. The input is an item as Radicale serves it. The output uses CRLF line
endings, has no empty lines, and writes BEGIN and END lines in upper case.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Iterator, Mapping, Optional, Sequence, Union

MAX_LINE_OCTETS = 75
# The control characters Radicale removes from an item before it parses it.
CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


@dataclass
class Component:
    """One BEGIN/END block. ``parts`` holds its content lines, each with its
    folds, and its subcomponents, in order."""

    name: str
    parts: list[Union[str, Component]] = field(default_factory=list)

    def lines(self) -> Iterator[str]:
        yield f"BEGIN:{self.name}"
        for part in self.parts:
            if isinstance(part, Component):
                yield from part.lines()
            else:
                yield part
        yield f"END:{self.name}"


def has_control_chars(text: str) -> bool:
    """Whether ``text`` holds a character that a form may not store. XML can't
    carry most of them to Radicale, and DEL and the C1 controls would be stored
    but normally invisible. Tabs and line breaks count too."""
    return any(unicodedata.category(ch) in ("Cc", "Cs") or ch in "\ufffe\uffff" for ch in text)


def split_logical(text: str) -> list[str]:
    """The content lines of ``text``, where a folded line keeps its folds.

    A lone CR is not a line break: Radicale serves one inside a parameter value
    as it was uploaded, and splitting there would turn the rest into a new line.
    """
    groups: list[list[str]] = []
    for line in re.split(r"\r?\n", text):
        if line.startswith((" ", "\t")) and groups:
            groups[-1].append(line)
        elif line:
            groups.append([line])
    return ["\r\n".join(group) for group in groups]


def unfold(line: str) -> str:
    return re.sub(r"\r\n[ \t]", "", line)


def parse(text: str) -> Component:
    """The one component ``text`` holds. Raises ValueError for anything else."""
    top = Component("")
    stack = [top]
    for line in split_logical(text):
        key, _, value = unfold(line).upper().partition(":")
        if key == "BEGIN":
            child = Component(value.strip())
            stack[-1].parts.append(child)
            stack.append(child)
        elif key == "END":
            if len(stack) == 1 or stack.pop().name != value.strip():
                raise ValueError("unbalanced BEGIN and END lines")
        else:
            stack[-1].parts.append(line)
    if len(stack) != 1 or len(top.parts) != 1 or not isinstance(top.parts[0], Component):
        raise ValueError("expected exactly one complete component")
    return top.parts[0]


def write(root: Component) -> str:
    return "\r\n".join(root.lines()) + "\r\n"


def prop_name(line: str) -> str:
    return re.split(r"[;:]", unfold(line), maxsplit=1)[0].upper()


def get_lines(comp: Component, name: str) -> list[str]:
    """The unfolded lines of ``comp``'s own property ``name`` (upper case)."""
    return [unfold(part) for part in comp.parts
            if isinstance(part, str) and prop_name(part) == name]


def split_line(line: str) -> tuple[str, list[str], str]:
    """An unfolded line as (name, parameters, value). Each parameter is the
    ``KEY=VALUE`` text with its quotes; the value is still escaped."""
    pieces: list[str] = []
    start, quoted = 0, False
    for i, ch in enumerate(line):
        if ch == '"':
            quoted = not quoted
        elif ch in ";:" and not quoted:
            pieces.append(line[start:i])
            start = i + 1
            if ch == ":":
                return pieces[0].upper(), pieces[1:], line[start:]
    raise ValueError("content line without a value")


def fold(line: str) -> str:
    """``line`` folded to at most 75 octets per physical line, between characters.

    Raises ValueError for a line break, which would make it more than one line.
    """
    if "\r" in line or "\n" in line:
        raise ValueError("line break in a content line")
    pieces = []
    start = used = 0
    for i, ch in enumerate(line):
        size = len(ch.encode())
        if used + size > MAX_LINE_OCTETS:
            pieces.append(line[start:i])
            start, used = i, 1  # the space that starts a continuation line
        used += size
    pieces.append(line[start:])
    return "\r\n ".join(pieces)


def set_props(comp: Component, changes: Mapping[str, Sequence[str]]) -> None:
    """Replace ``comp``'s own lines of each property named in ``changes``.

    ``changes`` maps an upper-case name to its new unfolded lines; an empty list
    removes the property. The new lines go where the property's first line was,
    or else before the first subcomponent. Subcomponents such as VALARM are not
    looked into.
    """
    pending = {name: [fold(line) for line in lines] for name, lines in changes.items()}
    parts: list[Union[str, Component]] = []
    for part in comp.parts:
        name = "" if isinstance(part, Component) else prop_name(part)
        if name in changes:
            parts += pending.pop(name, [])
        else:
            parts.append(part)
    at = next((i for i, part in enumerate(parts) if isinstance(part, Component)), len(parts))
    parts[at:at] = [line for lines in pending.values() for line in lines]
    comp.parts = parts


def text_line(name: str, value: str, params: Sequence[str] = ()) -> str:
    """An unfolded line for a TEXT property. Line breaks in ``value`` are written
    as the ``\\n`` escape, so it cannot add lines.

    Some text is changed so that Radicale reads it as text: control characters
    other than tab and line breaks are dropped, 20 or more other whitespace
    characters in a row become one space, and the hyphen in "quoted-printable"
    becomes U+2010.
    """
    value = CONTROLS.sub("", value.replace("\r\n", "\n").replace("\r", "\n"))
    # Radicale's parser ends a content line at a folded line of only whitespace
    # and reads what follows as a new one. 19 characters cannot fill a line.
    value = re.sub(r"[^\S\n]{20,}", " ", value)
    # Not icalendar's vText: it also reads a typed "\N" as a line break.
    for plain, escaped in (("\\", "\\\\"), (";", "\\;"), (",", "\\,"), ("\n", "\\n")):
        value = value.replace(plain, escaped)
    line = ";".join([name, *params]) + ":" + value
    # In a content line that names this encoding, Radicale's parser joins the
    # next line to any folded line ending in "=", which can be the next property.
    return re.sub(r"(?i)(quoted)-(printable)", "\\1\u2010\\2", line)


def time_line(name: str, value: date, tzid: Optional[str] = None,
              params: Sequence[str] = ()) -> str:
    """An unfolded line for a DATE or DATE-TIME property.

    With ``tzid``, the wall time of ``value`` is written for that zone. Without
    it, an aware ``value`` is written in UTC and a naive one as floating time.
    ``params`` are any other parameters; ``tzid`` is ignored for a date.
    """
    head = [name, *params]
    if not isinstance(value, datetime):
        head.append("VALUE=DATE")
        text = value.isoformat()
    else:
        suffix = ""
        if tzid is not None:
            quote = '"' if any(ch in tzid for ch in ":;,") else ""
            head.append(f"TZID={quote}{tzid}{quote}")
        elif value.tzinfo is not None:
            value, suffix = value.astimezone(timezone.utc), "Z"
        text = value.replace(tzinfo=None).isoformat(timespec="seconds") + suffix
    return ";".join(head) + ":" + text.replace("-", "").replace(":", "")


def touch(comp: Component, now: datetime) -> None:
    """Mark ``comp`` as changed at ``now`` (aware) and raise its SEQUENCE by one."""
    try:
        sequence = max(int(split_line(get_lines(comp, "SEQUENCE")[0])[2]), 0)
    except (IndexError, ValueError):
        sequence = 0
    set_props(comp, {"DTSTAMP": [time_line("DTSTAMP", now)],
                     "LAST-MODIFIED": [time_line("LAST-MODIFIED", now)],
                     "SEQUENCE": [f"SEQUENCE:{sequence + 1}"]})
