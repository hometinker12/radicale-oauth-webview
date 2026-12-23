"""The changes the web app makes to calendar items (pure functions).

The event form is read here, and a new event written from it. Each change takes
an item's text as Radicale serves it and returns the text to store instead. Only
the lines of the properties it sets or removes differ, see icaledit. A VTODO may
be added for one occurrence of a repeating task, and a VTIMEZONE for an event
that gets times of day.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Callable, Container, Mapping, Optional, cast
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
# The fields of the event form that hold text: (field, property, most characters).
_TEXT_FIELDS = (("title", "SUMMARY", MAX_SHORT_TEXT), ("location", "LOCATION", MAX_SHORT_TEXT),
                ("description", "DESCRIPTION", MAX_DESCRIPTION))
# The parts of a rule that keeps its pattern when the first occurrence moves, and
# the frequencies that fit dates as well as times.
_PLAIN_PARTS = {"FREQ", "INTERVAL", "COUNT", "WKST"}
_PLAIN_FREQUENCIES = {"DAILY", "WEEKLY", "MONTHLY", "YEARLY"}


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
        return _tzid(self.start)


def _tzid(start: date) -> str:
    if not isinstance(start, datetime) or _has_utc_time(start.tzinfo):
        return ""
    return str(start.tzinfo)


@dataclass
class EventShape:
    """What an item's lines say about the event that its edit form changes."""

    event: icaledit.Component  # the VEVENT without RECURRENCE-ID
    index: int  # of it, among the VEVENTs directly in the VCALENDAR
    repeats: bool
    start_locked: bool  # moving the start would not move the series as a whole
    attendees: bool


@dataclass
class CurrentEvent:
    """An event as its edit form shows it, in the form's time zone.

    ``start`` and ``end`` are as for EventData. ``start_tz`` and ``end_tz`` are
    the zones the stored start and end are in; None for a floating time, a time
    in a zone nothing defines, and a date. Without a stored end, ``end_tz`` is
    ``start_tz``. ``end_clamped`` is true for a stored end too early to show,
    in whose place ``end`` has the earliest one the form can.
    """

    title: str  # one line, like the location
    start: date
    end: date
    location: str
    description: str
    start_tz: Optional[tzinfo]
    end_tz: Optional[tzinfo]
    repeats: bool
    start_locked: bool
    attendees: bool
    end_clamped: bool

    @property
    def all_day(self) -> bool:
        return not isinstance(self.start, datetime)

    @property
    def too_long(self) -> set[str]:
        """The text fields the form leaves out, because they are over its limit."""
        return {name for name, _, limit in _TEXT_FIELDS if len(getattr(self, name)) > limit}

    def fields(self) -> dict[str, str]:
        """What the edit form holds for this event."""
        fields = {name: getattr(self, name) for name, _, _ in _TEXT_FIELDS
                  if name not in self.too_long}
        start, end = self.start, self.end
        if isinstance(start, datetime):
            end = cast(datetime, end)
            fields.update(start_date=start.date().isoformat(), start_time=f"{start:%H:%M}",
                          end_date=end.date().isoformat(), end_time=f"{end:%H:%M}")
        else:
            # The form's last day, and times for a user who unticks "All day".
            fields.update(all_day="on", start_date=start.isoformat(), start_time="09:00",
                          end_date=(end - timedelta(days=1)).isoformat(), end_time="10:00")
        return fields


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


def _form_time(form: Mapping[str, str], which: str, day: date, zone: ZoneInfo,
               floating: bool = False) -> datetime:
    """The time of day that the form gives for ``day``, in ``zone``. A
    ``floating`` time is kept as it was typed."""
    m = _TIME_RE.fullmatch(form.get(which + "_time", ""))
    if not m:
        raise FormError(f"Enter the {which} time.")
    wall = datetime.combine(day, time(int(m.group(1)), int(m.group(2))), zone)
    if floating:
        return wall
    # Through UTC, so that a time which a clock change skips moves forward. Of a
    # time that comes twice, this is the first.
    return wall.astimezone(timezone.utc).astimezone(zone)


def _form_text(form: Mapping[str, str], name: str) -> str:
    """The text of one field: a description with LF line breaks, anything else as
    one line."""
    text = form.get(name, "")
    if name == "description":
        return text.replace("\r\n", "\n").replace("\r", "\n")
    return " ".join(text.split())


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
    title = _checked_text("title", _form_text(form, "title"), MAX_SHORT_TEXT)
    location = _checked_text("location", _form_text(form, "location"), MAX_SHORT_TEXT)
    description = _form_text(form, "description")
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


def _plain_rule(line: str) -> bool:
    """Whether an RRULE line's series moves as a whole with its first occurrence."""
    value = icaledit.split_line(line)[2].upper()
    parts = dict(part.partition("=")[::2] for part in value.split(";") if part)
    return set(parts) <= _PLAIN_PARTS and parts.get("FREQ") in _PLAIN_FREQUENCIES


def event_shape(root: icaledit.Component) -> Optional[EventShape]:
    """The shape of the event in the VCALENDAR ``root``; None if it holds none
    that can be edited, such as only changed occurrences of a series.

    Read from the lines themselves, so that a property a calendar library can't
    read still counts.
    """
    events = [part for part in root.parts
              if isinstance(part, icaledit.Component) and part.name == "VEVENT"]
    changed = [bool(icaledit.get_lines(event, "RECURRENCE-ID")) for event in events]
    if all(changed):
        return None
    index = changed.index(False)
    event = events[index]
    rules = icaledit.get_lines(event, "RRULE")
    rdates = bool(icaledit.get_lines(event, "RDATE"))
    locked = (any(changed) or rdates or len(rules) > 1
              or any(icaledit.get_lines(event, name) for name in ("EXDATE", "EXRULE"))
              or not all(_plain_rule(rule) for rule in rules))
    return EventShape(event, index, repeats=any(changed) or rdates or bool(rules),
                      start_locked=locked,
                      attendees=any(icaledit.get_lines(e, "ATTENDEE") for e in events))


def _text_changes(event: icaledit.Component, current: CurrentEvent,
                  form: Mapping[str, str]) -> dict[str, list[str]]:
    """The lines for the text fields that differ from what the form showed."""
    changes: dict[str, list[str]] = {}
    shown = current.fields()
    for name, prop, limit in _TEXT_FIELDS:
        # A field the form didn't send, or left out as too long, stays as it is.
        if name not in form or name not in shown:
            continue
        value = _form_text(form, name)
        if value == shown[name] or not (value.strip() or shown[name].strip()):
            continue
        _checked_text(name, value, limit, allowed="\n\t" if name == "description" else "")
        changes[prop] = []
        if value.strip():
            old = icaledit.get_lines(event, prop)
            # ALTREP points to another form of the old text.
            params = [p for p in (icaledit.split_line(old[0])[1] if old else [])
                      if p.partition("=")[0].upper() != "ALTREP"]
            changes[prop] = [icaledit.text_line(prop, value, params)]
        if prop == "DESCRIPTION":
            changes["X-ALT-DESC"] = []  # Outlook's HTML copy
        if prop == "LOCATION":
            changes["X-APPLE-STRUCTURED-LOCATION"] = []  # Apple's map pin
    return changes


def _moment(value: date, floating: bool) -> date:
    """``value`` as something to compare a start and an end by."""
    if not isinstance(value, datetime):
        return value
    return value.replace(tzinfo=None) if floating else value.astimezone(timezone.utc)


def _moved(name: str, like: str, value: date, zone: Optional[tzinfo]) -> str:
    """A ``name`` line holding ``value``, written the way the line ``like`` is,
    in that line's ``zone``. Without a zone, the wall time of ``value`` is kept."""
    if isinstance(value, datetime) and zone is not None:
        local = value.astimezone(zone)
        # A time that comes twice is read as the first of the two.
        if local.replace(fold=0).astimezone(timezone.utc) != value.astimezone(timezone.utc):
            raise FormError("The clocks in the event's time zone show that time twice, "
                            "so it can't be stored here.")
        value = local
    return _same_form(name, like, value)


def _time_changes(event: icaledit.Component, current: CurrentEvent, form: Mapping[str, str],
                  zone: ZoneInfo) -> tuple[dict[str, list[str]], Optional[tuple[date, date]]]:
    """(the lines for a start or end that differs from what the form showed, and
    for an event that now has times of day instead of dates, those times).

    A locked start is not read from the form.
    """
    shown = current.fields()
    all_day = current.all_day if current.start_locked else bool(form.get("all_day"))
    toggled = all_day != current.all_day

    def edited(which: str) -> bool:
        names = [which + "_date"] if all_day else [which + "_date", which + "_time"]
        return toggled or any(form.get(name, "") != shown[name] for name in names)

    start_edited = not current.start_locked and edited("start")
    end_edited = edited("end")
    if not (start_edited or end_edited):
        return {}, None
    start, end = current.start, current.end
    start_floats = not toggled and current.start_tz is None
    end_floats = not toggled and current.end_tz is None
    floating = start_floats and end_floats
    if start_edited:
        start = _form_day(form, "start")
        if not all_day:
            start = _form_time(form, "start", start, zone, start_floats)
    if end_edited:
        end = _form_day(form, "end")
        if all_day:
            end += timedelta(days=1)
        else:
            end = _form_time(form, "end", end, zone, end_floats)
    starts = form if start_edited else shown  # a locked start isn't read from the form
    wall_start = (starts.get("start_date", ""), starts.get("start_time", ""))
    wall_end = (form.get("end_date", ""), form.get("end_time", ""))
    # The form shows an unchanged start without its seconds, and without saying
    # which of two equal times it is. An end typed as that means no length.
    if not all_day and not start_edited and wall_end == wall_start:
        end = start
    if all_day:
        if end <= start:
            raise FormError("The end is before the start.")
    elif _moment(end, floating) < _moment(start, floating):
        if wall_start <= wall_end:  # only a clock change put the start after the end
            if cast(datetime, start).fold:  # unchanged, and the second of two equal times
                raise FormError("The clocks show that time twice. An end typed here means "
                                "the first time, which is before the start.")
            raise FormError("The clocks skip the start time, which moves it past the end.")
        raise FormError("The end is before the start.")
    empty = not all_day and _moment(end, floating) == _moment(start, floating)

    changes: dict[str, list[str]] = {}
    if toggled:
        tzid = _tzid(start) or None
        changes["DTSTART"] = [icaledit.time_line("DTSTART", start, tzid)]
        changes["DTEND"] = [] if empty else [icaledit.time_line("DTEND", end, tzid)]
        changes["DURATION"] = []
        return changes, None if all_day else (start, end)
    start_line = icaledit.get_lines(event, "DTSTART")[0]
    end_lines = icaledit.get_lines(event, "DTEND")
    if start_edited:
        changes["DTSTART"] = [_moved("DTSTART", start_line, start, current.start_tz)]
    # Without a DTEND the end depends on the start, so it has to be written too,
    # and so has a stored end that the form showed as a later one.
    if end_edited or not end_lines or current.end_clamped or empty:
        like, like_zone = start_line, current.start_tz
        if end_lines and ("T" in icaledit.split_line(end_lines[0])[2]) != all_day:
            like, like_zone = end_lines[0], current.end_tz
        changes["DTEND"] = [] if empty else [_moved("DTEND", like, end, like_zone)]
        changes["DURATION"] = []
    return changes, None


def edit_event(ics: str, current: CurrentEvent, form: Mapping[str, str], zone: ZoneInfo,
               now: datetime, vtimezone: Callable[[datetime, datetime], str]) -> Optional[str]:
    """The item with what the submitted edit form changes, at ``now`` (aware); None
    if it changes nothing.

    ``current`` is calview.event_to_edit() of ``ics`` in ``zone``, the form's time
    zone, and ``vtimezone`` is calview.vtimezone. Only a field that differs from
    what the form showed is checked and written: a repeating event is changed as
    a whole series, and its changed occurrences keep their own lines. FormError
    for a value that can't be stored, ValueError or RecursionError for an item
    that can't be written.
    """
    root = icaledit.parse(ics)
    shape = event_shape(root)
    if shape is None:
        raise ValueError("the item has no event")
    changes = _text_changes(shape.event, current, form)
    times, timed = _time_changes(shape.event, current, form, zone)
    changes.update(times)
    if not changes:
        return None
    if timed is not None:
        start, end = cast(datetime, timed[0]), cast(datetime, timed[1])
        tzid = _tzid(start)
        defined = {icaledit.split_line(line)[2] for part in root.parts
                   if isinstance(part, icaledit.Component) and part.name == "VTIMEZONE"
                   for line in icaledit.get_lines(part, "TZID")}
        if tzid and tzid not in defined:
            root.parts.insert(root.parts.index(shape.event),
                              icaledit.parse(vtimezone(start, end)))
    icaledit.set_props(shape.event, changes)
    icaledit.touch(shape.event, now)
    return icaledit.write(root)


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
