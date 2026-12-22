"""The changes the web app makes to calendar items (pure functions).

Each takes an item's text as Radicale serves it and returns the text to store
instead. Only the lines of the properties it sets or removes differ, see
icaledit, and for one occurrence of a repeating task, a VTODO may be added.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional, cast

from radicale_oauth_webview.web import icaledit

# What a new changed occurrence doesn't take over from its series as it is.
_NOT_COPIED = ("RRULE", "RDATE", "EXRULE", "EXDATE", "RECURRENCE-ID", "DTSTART", "DUE",
               "STATUS", "COMPLETED", "PERCENT-COMPLETE")


class NotEditable(Exception):
    """The item is one the web app can't change."""


@dataclass
class Occurrence:
    """The occurrence of a repeating task that a change is for, as
    calview.task_occurrence() works it out."""

    rid: str  # as the form of its row sends it; "" for a completed series
    index: Optional[int]  # of the VTODO to change, among those in the VCALENDAR
    # Without an index, what a new changed occurrence gets, each value in the
    # kind and zone of the series' own property.
    recurrence_id: Optional[date] = None
    start: Optional[date] = None
    due: Optional[date] = None


def _same_form(name: str, line: str, value: date) -> str:
    """A ``name`` line holding ``value``, written the way ``line`` writes its date
    or time: with the same parameters, and as UTC if it does."""
    _, params, text = icaledit.split_line(line)
    if isinstance(value, datetime):
        value = value.replace(tzinfo=None)  # already the wall time of line's zone
    written = icaledit.time_line(name, value).rpartition(":")[2]
    return ";".join([name, *params]) + ":" + written + ("Z" if text.endswith("Z") else "")


def _new_occurrence(master: icaledit.Component, occurrence: Occurrence) -> icaledit.Component:
    """A VTODO that changes one occurrence of ``master``'s series: a copy, alarms
    included, with that occurrence's dates."""
    todo = icaledit.Component("VTODO", list(master.parts))
    start = icaledit.get_lines(master, "DTSTART")
    due = icaledit.get_lines(master, "DUE")
    changes: dict[str, list[str]] = {name: [] for name in _NOT_COPIED}
    changes["RECURRENCE-ID"] = [_same_form("RECURRENCE-ID", (start or due)[0],
                                           cast(date, occurrence.recurrence_id))]
    changes["DTSTART"] = [_same_form("DTSTART", line, cast(date, occurrence.start))
                          for line in start]
    changes["DUE"] = [_same_form("DUE", line, cast(date, occurrence.due)) for line in due]
    icaledit.set_props(todo, changes)
    return todo


def _task(ics: str, occurrence: Optional[Occurrence]
          ) -> tuple[icaledit.Component, icaledit.Component]:
    """(VCALENDAR, the VTODO to change) for an item that holds one task.

    For a repeating task that is the VTODO of ``occurrence``, added to the
    VCALENDAR if the item has none for it yet. Without ``occurrence``:
    LookupError if the item has no VTODO without RECURRENCE-ID, NotEditable for
    a repeating task.
    """
    root = icaledit.parse(ics)
    todos = [part for part in root.parts
             if isinstance(part, icaledit.Component) and part.name == "VTODO"]
    if occurrence is not None and occurrence.index is not None:
        return root, todos[occurrence.index]
    todo = next((t for t in todos if not icaledit.get_lines(t, "RECURRENCE-ID")), None)
    if todo is None:
        raise LookupError("the item has no task")
    if occurrence is not None:
        todo = _new_occurrence(todo, occurrence)
        root.parts.append(todo)
        return root, todo
    # A second VTODO is a changed occurrence.
    if len(todos) > 1 or any(icaledit.get_lines(todo, name) for name in ("RRULE", "RDATE")):
        raise NotEditable("the task repeats")
    return root, todo


def complete_task(ics: str, now: datetime, occurrence: Optional[Occurrence] = None) -> str:
    """The item with its task, or one ``occurrence`` of it, marked as completed
    at ``now`` (aware)."""
    root, todo = _task(ics, occurrence)
    icaledit.set_props(todo, {"STATUS": ["STATUS:COMPLETED"],
                              "COMPLETED": [icaledit.time_line("COMPLETED", now)],
                              "PERCENT-COMPLETE": ["PERCENT-COMPLETE:100"]})
    icaledit.touch(todo, now)
    return icaledit.write(root)


def reopen_task(ics: str, now: datetime, occurrence: Optional[Occurrence] = None) -> str:
    """The item with its task, or one ``occurrence`` of it, open again, changed
    at ``now`` (aware)."""
    if occurrence is not None and occurrence.index is None:
        raise NotEditable("the occurrence was never completed")
    root, todo = _task(ics, occurrence)
    icaledit.set_props(todo, {"STATUS": ["STATUS:NEEDS-ACTION"],
                              "COMPLETED": [],
                              "PERCENT-COMPLETE": ["PERCENT-COMPLETE:0"]})
    icaledit.touch(todo, now)
    return icaledit.write(root)
