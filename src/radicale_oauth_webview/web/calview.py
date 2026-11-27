"""Turn iCalendar data into what the web pages display (pure functions)."""

from __future__ import annotations

import calendar as pycal
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Iterable, Optional, Union

import icalendar
import recurring_ical_events

from radicale_oauth_webview.web.dav import Collection

log = logging.getLogger(__name__)
When = Union[date, datetime]
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MAX_SPAN_DAYS = 366


def _text(comp, name: str, default: str = "") -> str:
    value = comp.get(name)
    return str(value).strip() if value is not None else default


def _local(value: When, tz: tzinfo) -> When:
    if isinstance(value, datetime):
        if value.tzinfo is None:  # floating time: show as local wall-clock time
            value = value.replace(tzinfo=tz)
        return value.astimezone(tz)
    return value


def _parse(ics: str) -> Optional[icalendar.Calendar]:
    try:
        return icalendar.Calendar.from_ical(ics)
    except Exception as e:  # malformed data from some client shouldn't break the page
        log.warning("skipping unparsable calendar item: %s", e)
        return None


@dataclass
class Event:
    summary: str
    start: When
    end: When
    all_day: bool
    location: str
    description: str
    recurring: bool
    collection: Collection
    item: str

    def days_between(self, first: date, last: date) -> list[date]:
        """Days in [first, last] that this event covers."""
        if self.all_day:
            start_day, end_day = self.start, self.end - timedelta(days=1)
        else:
            start_day = self.start.date()
            end_day = (self.end - timedelta(microseconds=1)).date() if self.end > self.start else start_day
        end_day = min(end_day, start_day + timedelta(days=MAX_SPAN_DAYS))
        d, out = max(start_day, first), []
        while d <= min(end_day, last):
            out.append(d)
            d += timedelta(days=1)
        return out

    @property
    def sort_key(self) -> tuple:
        if self.all_day:
            return (0, self.start.toordinal(), self.summary.lower())
        return (1, self.start.timestamp(), self.summary.lower())


def event_times(comp, tz: tzinfo) -> Optional[tuple[When, When, bool]]:
    dtstart = comp.get("DTSTART")
    if dtstart is None:
        return None
    start = dtstart.dt
    if comp.get("DTEND") is not None:
        end = comp.get("DTEND").dt
    elif comp.get("DURATION") is not None:
        end = start + comp.get("DURATION").dt
    else:
        end = start if isinstance(start, datetime) else start + timedelta(days=1)
    if not isinstance(start, datetime):
        if isinstance(end, datetime):
            end = end.date()
        if end <= start:
            end = start + timedelta(days=1)
        return start, end, True
    start = _local(start, tz)
    end = _local(end, tz) if isinstance(end, datetime) else datetime.combine(end, time(), tz)
    return start, max(start, end), False


def expand_events(items: Iterable[tuple[str, str]], coll: Collection,
                  range_start: datetime, range_end: datetime, tz: tzinfo) -> list[Event]:
    events = []
    for item, ics in items:
        cal = _parse(ics)
        if cal is None:
            continue
        try:
            comps = recurring_ical_events.of(cal).between(range_start, range_end)
        except Exception as e:
            log.warning("skipping item %s, recurrence expansion failed: %s", item, e)
            continue
        recurring = any(c.get("RRULE") or c.get("RDATE") for c in cal.walk("VEVENT"))
        for comp in comps:
            times = event_times(comp, tz)
            if times is None:
                continue
            start, end, all_day = times
            events.append(Event(
                summary=_text(comp, "SUMMARY", "(no title)"), start=start, end=end,
                all_day=all_day, location=_text(comp, "LOCATION"),
                description=_text(comp, "DESCRIPTION"), recurring=bool(recurring),
                collection=coll, item=item))
    return events


# -- month grid ----------------------------------------------------------------

@dataclass
class Day:
    date: date
    in_month: bool
    is_today: bool
    events: list = field(default_factory=list)


def month_bounds(year: int, month: int, week_start: int) -> tuple[date, date]:
    """First grid day (inclusive) and the day after the last grid day."""
    first = date(year, month, 1)
    offset = (first.weekday() - week_start) % 7
    days = pycal.monthrange(year, month)[1]
    weeks = -(-(offset + days) // 7)
    grid_start = first - timedelta(days=offset)
    return grid_start, grid_start + timedelta(days=7 * weeks)


def weekday_headers(week_start: int) -> list[str]:
    return WEEKDAYS[week_start:] + WEEKDAYS[:week_start]


def build_month(year: int, month: int, week_start: int, events: Iterable[Event],
                today: date) -> list[list[Day]]:
    grid_start, grid_end = month_bounds(year, month, week_start)
    days: dict[date, Day] = {}
    d = grid_start
    while d < grid_end:
        days[d] = Day(d, d.month == month, d == today)
        d += timedelta(days=1)
    for e in events:
        for day in e.days_between(grid_start, grid_end - timedelta(days=1)):
            days[day].events.append(e)
    for day in days.values():
        day.events.sort(key=lambda e: e.sort_key)
    ordered = list(days.values())
    return [ordered[i:i + 7] for i in range(0, len(ordered), 7)]


def agenda(events: Iterable[Event], first: date, last: date) -> list[tuple[date, list[Event]]]:
    by_day: dict[date, list[Event]] = {}
    for e in events:
        for day in e.days_between(first, last):
            by_day.setdefault(day, []).append(e)
    return [(d, sorted(by_day[d], key=lambda e: e.sort_key)) for d in sorted(by_day)]


# -- single event ----------------------------------------------------------------

@dataclass
class EventDetail:
    summary: str
    start: When
    end: When
    all_day: bool
    location: str
    description: str
    recurring: bool
    url: str


def event_detail(ics: str, tz: tzinfo, occurrence: Optional[str] = None) -> Optional[EventDetail]:
    cal = _parse(ics)
    if cal is None:
        return None
    comps = cal.walk("VEVENT")
    if not comps:
        return None
    master = next((c for c in comps if c.get("RECURRENCE-ID") is None), comps[0])
    times = event_times(master, tz)
    if times is None:
        return None
    start, end, all_day = times
    recurring = master.get("RRULE") is not None or master.get("RDATE") is not None
    if occurrence and recurring:
        # Show the clicked occurrence, keeping the event's duration.
        try:
            occ = datetime.fromisoformat(occurrence)
        except ValueError:
            occ = None
        if occ is not None:
            duration = end - start
            if all_day:
                start = occ.date()
            else:
                start = _local(occ, tz)
            end = start + duration
            override = next((c for c in comps if c.get("RECURRENCE-ID") is not None and
                             _same_instance(c.get("RECURRENCE-ID").dt, start, tz)), None)
            if override is not None:
                master = override
                o_times = event_times(override, tz)
                if o_times:
                    start, end, all_day = o_times
    return EventDetail(
        summary=_text(master, "SUMMARY", "(no title)"), start=start, end=end, all_day=all_day,
        location=_text(master, "LOCATION"), description=_text(master, "DESCRIPTION"),
        recurring=recurring, url=_text(master, "URL"))


def _same_instance(rid: When, start: When, tz: tzinfo) -> bool:
    if isinstance(rid, datetime) and isinstance(start, datetime):
        return _local(rid, tz) == start
    if not isinstance(rid, datetime) and not isinstance(start, datetime):
        return rid == start
    return False


# -- tasks ------------------------------------------------------------------------

@dataclass
class Task:
    summary: str
    due: Optional[When]
    completed: bool
    completed_at: Optional[datetime]
    priority: int
    description: str
    overdue: bool


def parse_tasks(items: Iterable[tuple[str, str]], tz: tzinfo, now: datetime) -> list[Task]:
    tasks = []
    for _item, ics in items:
        cal = _parse(ics)
        if cal is None:
            continue
        for comp in cal.walk("VTODO"):
            if comp.get("RECURRENCE-ID") is not None:
                continue
            status = _text(comp, "STATUS").upper()
            if status == "CANCELLED":
                continue
            completed_prop = comp.get("COMPLETED")
            completed = status == "COMPLETED" or completed_prop is not None
            due = _local(comp.get("DUE").dt, tz) if comp.get("DUE") is not None else None
            if due is None:
                overdue = False
            elif isinstance(due, datetime):
                overdue = due < now
            else:
                overdue = due < now.date()
            try:
                priority = int(comp.get("PRIORITY", 0))
            except (TypeError, ValueError):
                priority = 0
            tasks.append(Task(
                summary=_text(comp, "SUMMARY", "(no title)"), due=due, completed=completed,
                completed_at=_local(completed_prop.dt, tz) if completed_prop is not None else None,
                priority=priority, description=_text(comp, "DESCRIPTION"),
                overdue=overdue and not completed))

    def key(t: Task):
        due = t.due
        if due is None:
            due_key = float("inf")
        elif isinstance(due, datetime):
            due_key = due.timestamp()
        else:
            due_key = datetime.combine(due, time(23, 59), tz).timestamp()
        return (due_key, t.priority or 10, t.summary.lower())

    return sorted(tasks, key=key)
