"""The changes the web app makes to calendar items (pure functions).

Each takes an item's text as Radicale serves it and returns the text to store
instead. Only the lines of the properties it sets or removes differ, see
icaledit.
"""

from __future__ import annotations

from datetime import datetime

from radicale_oauth_webview.web import icaledit


class NotEditable(Exception):
    """The item is one the web app can't change."""


def _task(ics: str) -> tuple[icaledit.Component, icaledit.Component]:
    """(VCALENDAR, its VTODO) for an item that holds one task that doesn't repeat.

    LookupError if it has no VTODO without RECURRENCE-ID, NotEditable for a
    repeating task.
    """
    root = icaledit.parse(ics)
    todos = [part for part in root.parts
             if isinstance(part, icaledit.Component) and part.name == "VTODO"]
    todo = next((t for t in todos if not icaledit.get_lines(t, "RECURRENCE-ID")), None)
    if todo is None:
        raise LookupError("the item has no task")
    # A second VTODO is a changed occurrence.
    if len(todos) > 1 or any(icaledit.get_lines(todo, name) for name in ("RRULE", "RDATE")):
        raise NotEditable("the task repeats")
    return root, todo


def complete_task(ics: str, now: datetime) -> str:
    """The item with its task marked as completed at ``now`` (aware)."""
    root, todo = _task(ics)
    icaledit.set_props(todo, {"STATUS": ["STATUS:COMPLETED"],
                              "COMPLETED": [icaledit.time_line("COMPLETED", now)],
                              "PERCENT-COMPLETE": ["PERCENT-COMPLETE:100"]})
    icaledit.touch(todo, now)
    return icaledit.write(root)


def reopen_task(ics: str, now: datetime) -> str:
    """The item with its task open again, changed at ``now`` (aware)."""
    root, todo = _task(ics)
    icaledit.set_props(todo, {"STATUS": ["STATUS:NEEDS-ACTION"],
                              "COMPLETED": [],
                              "PERCENT-COMPLETE": ["PERCENT-COMPLETE:0"]})
    icaledit.touch(todo, now)
    return icaledit.write(root)
