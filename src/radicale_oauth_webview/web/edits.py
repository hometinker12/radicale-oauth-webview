"""The changes the web app makes to calendar items (pure functions).

The event form is read here, and a new event written from it. Each change takes
an item's text as Radicale serves it and returns the text to store instead. Only
the lines of the properties it sets or removes differ, see icaledit, and for one
occurrence of a repeating task, a VTODO may be added.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Container, Mapping, Optional, cast
from zoneinfo import ZoneInfo

from radicale_oauth_webview.web import icaledit

# What a new changed occurrence doesn't take over from its series as it is.
_NOT_COPIED = ("RRULE", "RDATE", "EXRULE", "EXDATE", "RECURRENCE-ID", "DTSTART", "DUE",
               "STATUS", "COMPLETED", "PERCENT-COMPLETE")

MAX_SHORT_TEXT = 255  # characters of a title or a location
# Characters of a description. Even percent-encoded, the form then stays below
# the web app's limit on a request body.
MAX_DESCRIPTION = 4000
_DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")  # the one form fromisoformat() reads on 3.10 too
_TIME_RE = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")  # what a time input sends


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


class FormError(ValueError):
    """A submitted value that can't be stored. The text is for the user."""


def _has_utc_time(zone: Optional[tzinfo]) -> bool:
    """Whether ``zone`` had the time of UTC through 2000 to 2019, as UTC, GMT and
    Atlantic/Reykjavik did. Radicale's parser takes such a zone for UTC and adds
    Z to a time that names it, which RFC 5545 doesn't allow."""
    return all(not datetime(year, month, 1, tzinfo=zone).utcoffset()
               for year in range(2000, 2020) for month in range(1, 13))


@dataclass
class EventData:
    """An event as its form gives it. ``start`` and ``end`` are dates for an
    all-day event, ``end`` being the day after the last one, and otherwise
    datetimes in the form's time zone."""

    title: str
    start: date
    end: date
    location: str
    description: str

    @property
    def tzid(self) -> str:
        """The time zone to name with the start and end; "" for dates, and for a
        zone whose times are written in UTC, see _has_utc_time()."""
        if not isinstance(self.start, datetime) or _has_utc_time(self.start.tzinfo):
            return ""
        return str(self.start.tzinfo)


def day_arg(text: str) -> Optional[date]:
    """The date for YYYY-MM-DD in the years the views allow, else None."""
    if not _DAY_RE.fullmatch(text):
        return None
    try:
        day = date.fromisoformat(text)
    except ValueError:
        return None
    return day if 1900 <= day.year <= 2200 else None


def _form_day(form: Mapping[str, str], which: str) -> date:
    day = day_arg(form.get(which + "_date", ""))
    if day is None:
        raise FormError(f"Enter the {which} date, in a year from 1900 to 2200.")
    return day


def _form_time(form: Mapping[str, str], which: str, day: date, zone: ZoneInfo) -> datetime:
    m = _TIME_RE.fullmatch(form.get(which + "_time", ""))
    if not m:
        raise FormError(f"Enter the {which} time.")
    wall = datetime.combine(day, time(int(m.group(1)), int(m.group(2))), zone)
    # Through UTC, so that a time which a clock change skips moves forward. Of a
    # time that comes twice, this is the first.
    return wall.astimezone(timezone.utc).astimezone(zone)


def _checked_text(name: str, text: str, limit: int, allowed: str = "") -> str:
    """``text``, if it can be stored as the ``name`` of an event."""
    if len(text) > limit:
        raise FormError(f"The {name} is longer than {limit} characters.")
    if icaledit.has_control_chars(text.translate(str.maketrans("", "", allowed))):
        raise FormError(f"The {name} can't contain control characters.")
    return text


def parse_event_form(form: Mapping[str, str], timezones: Container[str]) -> EventData:
    """The event that a submitted form describes; FormError if it describes none.

    The times are read in the zone the form names, one of ``timezones``. A title
    or location becomes one line.
    """
    name = form.get("tz", "")
    if name not in timezones:
        raise FormError("Unknown timezone.")
    zone = ZoneInfo(name)
    title = _checked_text("title", " ".join(form.get("title", "").split()), MAX_SHORT_TEXT)
    location = _checked_text("location", " ".join(form.get("location", "").split()),
                             MAX_SHORT_TEXT)
    description = form.get("description", "").replace("\r\n", "\n").replace("\r", "\n")
    _checked_text("description", description, MAX_DESCRIPTION, allowed="\n\t")
    start, end = _form_day(form, "start"), _form_day(form, "end")
    if form.get("all_day"):  # the times are ignored
        if end < start:
            raise FormError("The end is before the start.")
        end += timedelta(days=1)  # DTEND is the day after the last one
    else:
        # As typed. _form_time() accepts only times that sort as text.
        in_order = (start, form.get("start_time", "")) <= (end, form.get("end_time", ""))
        start = _form_time(form, "start", start, zone)
        end = _form_time(form, "end", end, zone)
        if end < start:
            if in_order:  # only moving a skipped start forward put it after the end
                raise FormError("The clocks skip the start time, which moves it past the end.")
            raise FormError("The end is before the start.")
    return EventData(title, start, end, location, description)


def new_event_ics(data: EventData, uid: str, now: datetime, vtimezone: str = "") -> str:
    """A VCALENDAR with one new event, created at ``now`` (aware).

    ``vtimezone`` is the VTIMEZONE of ``data.tzid``, and empty without one.
    """
    tzid = data.tzid or None
    lines = [f"UID:{uid}", icaledit.time_line("DTSTAMP", now),
             icaledit.time_line("LAST-MODIFIED", now), "SEQUENCE:0"]
    if data.title:
        lines.append(icaledit.text_line("SUMMARY", data.title))
    lines.append(icaledit.time_line("DTSTART", data.start, tzid))
    if data.end != data.start:  # a DTEND must be later; without one the event ends at its start
        lines.append(icaledit.time_line("DTEND", data.end, tzid))
    if data.location:
        lines.append(icaledit.text_line("LOCATION", data.location))
    if data.description.strip():
        lines.append(icaledit.text_line("DESCRIPTION", data.description))
    event = icaledit.Component("VEVENT", [icaledit.fold(line) for line in lines])
    root = icaledit.Component("VCALENDAR",
                              ["VERSION:2.0", "PRODID:-//radicale-oauth-webview//EN"])
    if vtimezone:
        root.parts.append(icaledit.parse(vtimezone))
    root.parts.append(event)
    return icaledit.write(root)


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
