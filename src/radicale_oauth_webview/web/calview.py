"""Turn iCalendar data into what the web pages display (pure functions)."""

from __future__ import annotations

import calendar as pycal
import faulthandler
import logging
import re
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo
from time import monotonic
from typing import Iterable, Iterator, Optional, Union, cast

import dateutil.rrule
import icalendar
from icalendar.timezone import tzp
import recurring_ical_events

from radicale_oauth_webview.web import edits, icaledit
from radicale_oauth_webview.web.dav import Collection
from radicale_oauth_webview.web.logsafe import log_safe

log = logging.getLogger(__name__)
When = Union[date, datetime]
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MAX_SPAN_DAYS = 366

# Limits on expanding events and tasks, so that one hostile item (say
# RRULE:FREQ=SECONDLY) can't tie up a worker. The time limits leave room: on a
# desktop, with an IANA time zone such as Europe/Berlin, a daily event since
# 1900 takes about 0.2 s and an hourly one since 2000 about 1 s, and a page of
# ordinary events far less than PAGE_SECONDS. An item that brings its own
# VTIMEZONE definition (Outlook's "Customized Time Zone") is much slower,
# because dateutil looks up each time in such a zone by scanning its rules
# from their start. The limits count wall-clock time, so a slow or busy host
# reaches them sooner. expansion_turn() keeps the threads of one process from
# expanding at once; rendering in other threads can still slow a turn a little.
MAX_OCCURRENCES = 2000         # per item in the requested range
MAX_SEARCH_OCCURRENCES = 5000  # the same for a search, whose range is three years:
                               # four times a day is under 4,400
MAX_DATES_PER_PERIOD = 20_000  # bound on the dates one pass may build (counted
                               # conservatively), and on BYHOUR x BYMINUTE x
                               # BYSECOND times per item
ITEM_SECONDS = 2.0             # per item
PAGE_SECONDS = 5.0             # shared by every item of one page
MAX_LIST_TEXT = 300            # characters of summary and location kept per event
MAX_DAY_ENTRIES = 10_000       # per page; an event shown on three days counts three
TURN_SECONDS = 30.0            # a turn held this long ends the process


@dataclass
class Skipped:
    """What one page left out, for its notice. Pass the same object to every
    call for the page."""
    items: int = 0           # events and tasks that couldn't be shown
    truncated: bool = False  # MAX_DAY_ENTRIES was reached


class ExpansionLimit(Exception):
    """An item, or a page, went over one of the limits above."""


# Kept on dateutil's module so that the wrappers installed below, which stay
# installed if this module is reloaded, read the same deadline.
_limit = dateutil.rrule.__dict__.setdefault("_radicale_oauth_webview_limit", threading.local())


def page_deadline() -> float:
    """The deadline to pass to every expand_events or parse_tasks call for one page;
    expansion_turn() yields it."""
    return monotonic() + PAGE_SECONDS


_turn_lock = threading.Lock()


@contextmanager
def expansion_turn() -> Iterator[float]:
    """Take this process's turn to read calendar data; yields the page deadline.

    Parse and expand only inside a turn. The limits above count wall-clock time,
    so threads doing this at once would share the interpreter, reach them several
    times sooner and leave items out. The deadline starts when the turn does: the
    wait for it doesn't count. Keep requests to other servers outside the turn,
    and don't take a turn inside one, which would never start.

    Some work has no limit (such as the rules of a VTIMEZONE), and with threads
    gunicorn's --timeout doesn't end a single request. So a turn held for
    TURN_SECONDS ends the whole process, printing every thread's stack to stderr,
    and gunicorn starts a new worker.
    """
    with _turn_lock:
        # sys.__stderr__: it needs a real file, which a replaced sys.stderr may lack.
        # typeshed leaves out None (no console), which faulthandler takes as sys.stderr.
        faulthandler.dump_traceback_later(TURN_SECONDS, exit=True, file=sys.__stderr__)  # type: ignore[arg-type]
        try:
            yield page_deadline()
        finally:
            faulthandler.cancel_dump_traceback_later()


def _check_deadline() -> None:
    deadline = getattr(_limit, "deadline", None)
    if deadline is not None and monotonic() > deadline:
        raise ExpansionLimit("recurrence took too long to expand")


def _dates_per_period(rule: dateutil.rrule.rrule, days: int) -> int:
    """An upper bound on the dates one pass of rrule._iter builds.

    YEARLY to DAILY build each day of the period that passes the BY* day
    filters times every BYHOUR x BYMINUTE x BYSECOND time (rule._timeset).
    Which days pass isn't known before the pass, so every day of the period
    is counted: a rule with many times of day on one day a year can be
    refused although it builds few dates. HOURLY and shorter cover one hour
    or less per pass, at most 3,600 times; they count as one, which is only
    safe while MAX_DATES_PER_PERIOD is above 3,600. With BYSETPOS, each
    position scans the period's days again.
    """
    times = len(rule._timeset) if rule._timeset is not None else 1  # type: ignore[attr-defined]
    return days * (times + len(rule._bysetpos or ()))  # type: ignore[attr-defined]


def _guard_rrule() -> None:
    """Stop dateutil's rule iteration at the item's deadline.

    dateutil checks UNTIL only when it produces a date, so a rule whose BY*
    parts never match (FREQ=DAILY;BYMONTH=2;BYMONTHDAY=31) loops to the year
    9999 without producing one. Each pass of rrule._iter starts by asking
    _iterinfo for the period's days, so the deadline is checked there. One
    pass could still build every day of a year times every BYHOUR x BYMINUTE
    x BYSECOND time, 31 million dates, so a rule whose pass would build more
    than MAX_DATES_PER_PERIOD is refused before that pass. What is left of a
    pass is a bounded search; the longest found takes about a tenth of a
    second.

    A cached rule replays the dates it has already built without new passes,
    and recurring_ical_events (3.8.2 through 3.10.3 at least) walks the
    master rule again for each override that has its own RRULE and a lower
    SEQUENCE, so rules built while a deadline is set are not cached. That
    makes a series with such overrides slower, and long-running ones can
    reach the limit.

    Only rules built while a deadline is set are checked; they are marked
    when they are built. Others may be inside a cached rule set: dateutil
    holds its lock while it extends the cache and doesn't release it if that
    raises, so raising there would hang the next use. icalendar builds such
    rule sets for each VTIMEZONE it parses; they are rebuilt for every
    parsed item and freed after it, but the work they do is still not
    bounded here.

    Building rules is not checked: an item may have up to 20,000 RRULE lines
    (_check_rule_times), which takes about a second to build on a desktop.

    Outside _item_deadline() no deadline is set and nothing changes. The
    wrappers are installed once per process; if this module is reloaded they
    keep raising the first copy's ExpansionLimit and reading its limits. Import
    fails if dateutil no longer has _iterinfo and its dayset methods,
    rrulebase.__init__ and between, or rruleset._iter; the rule
    attributes _dates_per_period reads are looked up per item, so if those
    change, every item with an RRULE fails to expand, with a warning.
    """
    info = dateutil.rrule._iterinfo
    if getattr(info.ddayset, "_deadline_guard", False):
        return
    for name in ("ydayset", "mdayset", "wdayset", "ddayset"):
        # A default on purpose: each wrapper keeps the original of its own name.
        def dayset(self, *args, _original=getattr(info, name)):  # noqa: B008
            checked = (getattr(_limit, "deadline", None) is not None
                       and getattr(self.rrule, "_guarded", False))
            if checked:
                _check_deadline()
            days, start, end = _original(self, *args)
            if checked and _dates_per_period(self.rrule, end - start) > MAX_DATES_PER_PERIOD:
                raise ExpansionLimit("recurrence builds too many dates per period")
            return days, start, end
        dayset._deadline_guard = True  # type: ignore[attr-defined]
        setattr(info, name, dayset)

    original_init = dateutil.rrule.rrulebase.__init__

    def __init__(self, cache=False):
        guarded = getattr(_limit, "deadline", None) is not None
        original_init(self, cache and not guarded)
        self._guarded = guarded
    dateutil.rrule.rrulebase.__init__ = __init__  # type: ignore[method-assign]

    # recurring_ical_events keeps RDATEs in a rule set of their own and walks
    # it again for some overrides; those walks make no rule passes.
    original_set_iter = dateutil.rrule.rruleset._iter  # type: ignore[attr-defined]

    def _iter(self):
        if not getattr(self, "_guarded", False):
            yield from original_set_iter(self)
            return
        for value in original_set_iter(self):
            _check_deadline()
            yield value
    dateutil.rrule.rruleset._iter = _iter  # type: ignore[attr-defined]

    # between() returns a finished list, and recurring_ical_events then does
    # work for every date in it, also for dates outside the shown range that
    # build no occurrence. Hand guarded lists out one checked date at a time.
    original_between = dateutil.rrule.rrulebase.between

    def between(self, after, before, inc=False, count=1):
        dates = original_between(self, after, before, inc, count)
        if not getattr(self, "_guarded", False):
            return dates
        return _checked(dates)
    dateutil.rrule.rrulebase.between = between  # type: ignore[method-assign]


def _checked(dates: list) -> Iterator:
    for value in dates:
        _check_deadline()
        yield value


_guard_rrule()


@contextmanager
def _item_deadline(page: Optional[float]) -> Iterator[None]:
    deadline = monotonic() + ITEM_SECONDS
    _limit.deadline = deadline if page is None else min(deadline, page)
    try:
        yield
    finally:
        _limit.deadline = None


def _text(comp, name: str, default: str = "") -> str:
    value = comp.get(name)
    return str(value).strip() if value is not None else default


def _local(value: When, tz: tzinfo) -> When:
    if isinstance(value, datetime):
        if value.tzinfo is None:  # floating time: show as local wall-clock time
            value = value.replace(tzinfo=tz)
        return value.astimezone(tz)
    return value


# icalendar caches each VTIMEZONE it parses by TZID, process-wide, and the first
# definition of a name wins. Left alone, one user's item would decide what the
# same TZID means in everyone else's items, and distinct TZIDs would grow the
# cache without bound. So each item is parsed with an empty cache, which is
# emptied again afterwards. The lock keeps two parses from clearing each
# other's entries. use_default() also resets the provider to zoneinfo, so a
# later tzp.use_pytz() elsewhere would be undone.
_parse_lock = threading.Lock()


def _err(e: Exception) -> str:
    """An exception's text for a log line: escaped and cut short, because icalendar
    quotes the whole bad content line."""
    return log_safe(str(e), 200)


def _parse(ics: str) -> Optional[icalendar.Calendar]:
    try:
        with _parse_lock:
            tzp.use_default()  # isolates this parse from earlier items
            try:
                return icalendar.Calendar.from_ical(ics)
            finally:
                tzp.use_default()  # frees this item's entries
    except Exception as e:  # malformed data from some client shouldn't break the page
        log.warning("skipping unparsable calendar item: %s", _err(e))
        return None


def vtimezone(start: datetime, end: datetime) -> str:
    """The VTIMEZONE of ``start``'s zone (a ZoneInfo) for an event from ``start``
    to ``end``: its clock changes from 1970 to 2038, or further back or on if
    the event needs that.

    Not Calendar.add_missing_timezones(), which looks the zone up again by name,
    through the parser's cache. This reads the given zone and nothing from that
    cache, so it needs no _parse_lock.
    """
    zone = cast(tzinfo, start.tzinfo)
    first = date(min(1970, start.year - 1), 1, 1)
    last = date(max(2038, end.year + 2), 1, 1)
    text = icalendar.Timezone.from_tzinfo(zone, str(zone), first, last).to_ical().decode()
    # One RDATE value to a line: Radicale's parser keeps only the first of a list.
    lines: list[str] = []
    for line in icaledit.split_logical(text):
        name, _, value = icaledit.unfold(line).partition(":")
        lines += [f"RDATE:{v}" for v in value.split(",")] if name == "RDATE" else [line]
    return "".join(line + "\r\n" for line in lines)


@dataclass
class Event:
    summary: str
    start: When
    end: When
    all_day: bool
    location: str
    recurring: bool
    collection: Collection
    item: str
    rid: str = ""  # the occurrence's RECURRENCE-ID, to tell it from its neighbors

    def days_between(self, first: date, last: date) -> list[date]:
        """Days in [first, last] that this event covers."""
        if self.all_day:
            start_day, end_day = self.start, self.end - timedelta(days=1)
        else:
            start, end = cast(datetime, self.start), cast(datetime, self.end)
            start_day = start.date()
            end_day = (end - timedelta(microseconds=1)).date() if end > start else start_day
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
        return (1, cast(datetime, self.start).timestamp(), self.summary.lower())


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


def _check_rule_times(cal: icalendar.Calendar) -> None:
    """Refuse before dateutil builds the rules: for YEARLY to DAILY it builds
    every BYHOUR x BYMINUTE x BYSECOND time with the rule, up to 86,400 per
    RRULE line. Shorter frequencies are counted too, which is stricter than
    needed. (recurring_ical_events ignores EXRULE.) Reads the parsed rules, so
    folding and parameters are read the way icalendar reads them."""
    total = 0
    for comp in cal.walk("VEVENT") + cal.walk("VTODO"):
        rules = comp.get("RRULE") or []
        for rule in rules if isinstance(rules, list) else [rules]:
            times = 1
            for part in ("BYHOUR", "BYMINUTE", "BYSECOND"):
                times *= len(rule.get(part) or (0,))
            total += times
    if total > MAX_DATES_PER_PERIOD:
        raise ExpansionLimit("recurrence rules have too many times of day")


def _occurrences(cal: icalendar.Calendar, range_start: datetime,
                 range_end: datetime, component: str = "VEVENT",
                 limit: Optional[int] = None) -> list:
    """recurring_ical_events' between(), built one occurrence at a time so the
    limits stop it early. ``limit`` is MAX_OCCURRENCES unless given."""
    if limit is None:
        limit = MAX_OCCURRENCES
    _check_rule_times(cal)
    query = recurring_ical_events.of(cal, components=(component,))
    comps: list = []
    for series in query.series:
        for occurrence in series.between(range_start, range_end):
            if len(comps) == limit:
                raise ExpansionLimit(f"more than {limit} occurrences")
            _check_deadline()
            comps.append(occurrence.as_component(query.keep_recurrence_attributes))
    return comps


def expand_events(items: Iterable[tuple[str, str]], coll: Collection,
                  range_start: datetime, range_end: datetime, tz: tzinfo,
                  deadline: Optional[float] = None,
                  skipped: Optional[Skipped] = None,
                  match: Optional[str] = None) -> list[Event]:
    """Occurrences in [range_start, range_end).

    With ``match``, only those whose own SUMMARY, LOCATION or DESCRIPTION, in
    full, holds that text, ignoring case. An item in which no VEVENT does is
    not expanded, and not counted as skipped; the others may have up to
    MAX_SEARCH_OCCURRENCES occurrences.

    An item that goes over a limit above is skipped with a warning. Pass the
    same page_deadline() to every call for a page: once it passes, the
    remaining items of the page are skipped too. Each skipped item is counted
    once in skipped.items, however many of its occurrences are missing.
    """
    if skipped is None:
        skipped = Skipped()
    events = []
    needle = None if match is None else match.casefold()
    limit = None if match is None else MAX_SEARCH_OCCURRENCES
    items = list(items)
    for n, (item, ics) in enumerate(items):
        if deadline is not None and monotonic() > deadline:  # don't even parse the rest
            log.warning("page took too long to expand, skipping %d items from %s",
                        len(items) - n, log_safe(item))
            skipped.items += len(items) - n
            break
        cal = _parse(ics)
        if cal is None:
            skipped.items += 1
            continue
        # Search each value once: occurrences share them, and a long
        # description times every occurrence would be slow.
        found: dict[int, tuple[object, bool]] = {}

        def matches(comp, needle: str) -> bool:
            for name in ("SUMMARY", "LOCATION", "DESCRIPTION"):
                value = comp.get(name)
                if value is None:
                    continue
                if id(value) not in found:  # noqa: B023
                    # A list if the property is there more than once.
                    values = value if isinstance(value, list) else [value]
                    found[id(value)] = (value, any(needle in str(v).casefold()  # noqa: B023
                                                   for v in values))
                if found[id(value)][1]:  # noqa: B023
                    return True
            return False

        # Expanding is the slow part, so an item that can't match isn't: it
        # would use up the page's time for the items that can.
        if needle is not None and not any(matches(c, needle) for c in cal.walk("VEVENT")):
            continue
        try:
            with _item_deadline(deadline):
                comps = _occurrences(cal, range_start, range_end, limit=limit)
        except ExpansionLimit as e:
            log.warning("skipping item %s: %s", log_safe(item), _err(e))
            skipped.items += 1
            continue
        except Exception as e:
            log.warning("skipping item %s, recurrence expansion failed: %s",
                        log_safe(item), _err(e))
            skipped.items += 1
            continue
        recurring = any(c.get("RRULE") or c.get("RDATE") for c in cal.walk("VEVENT"))
        # Occurrences share their property values: convert each one once, and
        # keep the value referenced so that its id() is not reused.
        texts: dict[int, tuple[object, str]] = {}

        # Called only within this iteration, so it sees this item's texts.
        def text(comp, name: str, default: str = "") -> str:
            value = comp.get(name)
            if value is None:
                return default
            if id(value) not in texts:  # noqa: B023
                texts[id(value)] = (value, str(value).strip()[:MAX_LIST_TEXT])  # noqa: B023
            return texts[id(value)][1]  # noqa: B023

        unusable = False  # an occurrence without a start
        for comp in comps:
            if needle is not None and not matches(comp, needle):
                continue
            times = event_times(comp, tz)
            if times is None:
                unusable = True
                continue
            start, end, all_day = times
            events.append(Event(
                summary=text(comp, "SUMMARY", "(no title)"), start=start, end=end,
                all_day=all_day, location=text(comp, "LOCATION"),
                recurring=bool(recurring), collection=coll, item=item,
                rid=_rid_text(comp, tz)))
        skipped.items += unusable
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


def _first_day(e: Event) -> date:
    return e.start if e.all_day else cast(datetime, e.start).date()


def _by_day(events: Iterable[Event], first: date, last: date,
            skipped: Optional[Skipped] = None) -> dict[date, list[Event]]:
    """Each event under each day in [first, last] it covers, earliest events
    first, and at most MAX_DAY_ENTRIES in all: one event over many days times
    many occurrences would otherwise make a page of millions of rows. Reaching
    that sets skipped.truncated."""
    if skipped is None:
        skipped = Skipped()
    by_day: dict[date, list[Event]] = {}
    entries = 0
    for e in sorted(events, key=_first_day):
        for day in e.days_between(first, last):
            if entries == MAX_DAY_ENTRIES:
                log.warning("page has more than %d event days, leaving out the rest",
                            MAX_DAY_ENTRIES)
                skipped.truncated = True
                return by_day
            by_day.setdefault(day, []).append(e)
            entries += 1
    return by_day


def build_month(year: int, month: int, week_start: int, events: Iterable[Event],
                today: date, skipped: Optional[Skipped] = None) -> list[list[Day]]:
    grid_start, grid_end = month_bounds(year, month, week_start)
    days: dict[date, Day] = {}
    d = grid_start
    while d < grid_end:
        days[d] = Day(d, d.month == month, d == today)
        d += timedelta(days=1)
    by_day = _by_day(events, grid_start, grid_end - timedelta(days=1), skipped)
    for day, day_events in by_day.items():
        days[day].events = day_events
    for cell in days.values():
        cell.events.sort(key=lambda e: e.sort_key)
    ordered = list(days.values())
    return [ordered[i:i + 7] for i in range(0, len(ordered), 7)]


def agenda(events: Iterable[Event], first: date, last: date,
           skipped: Optional[Skipped] = None) -> list[tuple[date, list[Event]]]:
    by_day = _by_day(events, first, last, skipped)
    return [(d, sorted(by_day[d], key=lambda e: e.sort_key)) for d in sorted(by_day)]


# -- search ----------------------------------------------------------------------

def _start_order(e: Event) -> tuple:
    return (_first_day(e), e.sort_key)


def _not_over(e: Event, today: date) -> bool:
    """Whether the event starts today or later, or still runs today."""
    if e.all_day:
        return e.end > today
    start, end = cast(datetime, e.start), cast(datetime, e.end)
    return start.date() >= today or end > datetime.combine(today, time(), end.tzinfo)


def search_results(events: Iterable[Event], today: date,
                   limit: int) -> tuple[list[Event], int]:
    """One occurrence of each item in ``events``, sorted by start, and how many
    more there were than ``limit``.

    An item stands for its next occurrence that isn't over before today, or
    else its latest one. Over the limit, the next ones stay, soonest first,
    then the latest of the past ones.
    """
    ahead: dict[tuple[str, str], Event] = {}
    past: dict[tuple[str, str], Event] = {}
    for e in events:
        key = (e.collection.id, e.item)
        if _not_over(e, today):
            if key not in ahead or _start_order(e) < _start_order(ahead[key]):
                ahead[key] = e
        elif key not in past or _start_order(e) > _start_order(past[key]):
            past[key] = e
    ranked = sorted(ahead.values(), key=_start_order)
    ranked += sorted((e for key, e in past.items() if key not in ahead),
                     key=_start_order, reverse=True)
    return sorted(ranked[:limit], key=_start_order), max(0, len(ranked) - limit)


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
    editable: bool  # whether the page may offer to edit it
    series: bool  # the item repeats, or holds several occurrences, all deleted with it
    attendees: bool


def event_detail(ics: str, tz: tzinfo, occurrence: Optional[str] = None,
                 rid: Optional[str] = None) -> Optional[EventDetail]:
    cal = _parse(ics)
    if cal is None:
        return None
    comps = cal.walk("VEVENT")
    if not comps:
        return None
    master = next((c for c in comps if c.get("RECURRENCE-ID") is None), comps[0])
    try:  # a time near year 1 or 9999 can't be shown in every time zone
        times = event_times(master, tz)
    except OverflowError as e:
        log.warning("can't show event, date out of range: %s", _err(e))
        return None
    if times is None:
        return None
    start, end, all_day = times
    recurring = master.get("RRULE") is not None or master.get("RDATE") is not None
    if occurrence and recurring:
        # Show the clicked occurrence, keeping the event's duration. The value
        # comes from the URL; one that can't be shown falls back to the event.
        try:
            occ = parse_link_time(occurrence)
            occ_start = occ.date() if all_day else _local(occ, tz)
            occ_end = occ_start + (end - start)  # type: ignore[operator]
        except (ValueError, OverflowError):
            occ = None
        if occ is not None:
            start, end = occ_start, occ_end
            # Which changed occurrence was clicked. Links carry the occurrence's
            # RECURRENCE-ID (rid) next to its start; with it only an override
            # with exactly that RECURRENCE-ID matches, so a plain occurrence at
            # the time an override moved onto stays itself. A link without a
            # usable rid (an older one) is matched by start: the override that
            # starts there, else one whose RECURRENCE-ID is there.
            occ_rid = None
            if rid:
                try:
                    r = parse_link_time(rid)
                    occ_rid = r.date() if all_day else _local(r, tz)
                except (ValueError, OverflowError):
                    pass
            found = []
            for comp in comps:
                try:  # one bad changed occurrence mustn't hide the others
                    cid = comp.get("RECURRENCE-ID")
                    if cid is None:
                        continue
                    found.append((comp, cid.dt, event_times(comp, tz)))
                except OverflowError as e:
                    log.warning("can't show changed occurrence, date out of range: %s",
                                _err(e))
                except Exception as e:
                    log.warning("skipping changed occurrence, can't read it: %s", _err(e))
            override = o_times = None
            for comp, cid, comp_times in found:
                try:
                    if occ_rid is not None:
                        hit = _same_instance(cid, occ_rid, tz)
                    else:
                        hit = comp_times is not None and _same_instance(comp_times[0], start, tz)
                except OverflowError:
                    continue
                if hit:
                    override, o_times = comp, comp_times
                    break
            if override is None and occ_rid is None:
                for comp, cid, comp_times in found:
                    try:
                        hit = _same_instance(cid, start, tz)
                    except OverflowError:
                        continue
                    if hit:
                        override, o_times = comp, comp_times
                        break
            later = False
            if override is None and occ_rid is not None:
                # An occurrence after a RANGE=THISANDFUTURE override takes its
                # details from the latest such override at or before it.
                latest = None
                for comp, cid, comp_times in found:
                    try:
                        if (_this_and_future(comp) and _not_after(cid, occ_rid, tz)
                                and (latest is None or _not_after(latest[1], cid, tz))):
                            latest = (comp, cid, comp_times)
                    except OverflowError:
                        continue
                if latest is not None:
                    override, _, o_times = latest
                    later = True
            if override is not None:
                master = override
                if o_times and later:
                    # The pages place each later occurrence where the override
                    # moved the series, as all-day or timed like the series,
                    # and the link carries that start: keep it, with the
                    # override's duration (in whole days, at least one, for an
                    # all-day series).
                    o_start, o_end, _ = o_times
                    length = o_end - o_start  # type: ignore[operator]
                    if all_day:
                        length = timedelta(days=max(1, length.days))
                    try:
                        end = start + length
                    except OverflowError:
                        start, end, all_day = o_times
                elif o_times:
                    start, end, all_day = o_times
    return EventDetail(
        summary=_text(master, "SUMMARY", "(no title)"), start=start, end=end, all_day=all_day,
        location=_text(master, "LOCATION"), description=_text(master, "DESCRIPTION"),
        recurring=recurring, url=_text(master, "URL"),
        editable=any(c.name == "VEVENT" and c.get("RECURRENCE-ID") is None
                     for c in cal.subcomponents),
        series=recurring or len(comps) > 1,
        attendees=any(c.get("ATTENDEE") is not None for c in comps))


def _first_text(comp, name: str) -> str:
    """A TEXT property as it is stored, spaces and line breaks included; of one
    given more than once, the first."""
    value = comp.get(name)
    if isinstance(value, list):
        value = value[0]
    return "" if value is None else str(value)


def event_to_edit(ics: str, tz: tzinfo) -> Optional[edits.CurrentEvent]:
    """The item's event as its edit form shows it in ``tz``: of a series, the
    series itself with its first occurrence's dates. None if there is no event
    that can be edited or shown."""
    cal = _parse(ics)
    if cal is None:
        return None
    try:
        shape = edits.event_shape(icaledit.parse(ics))
        if shape is None:
            return None
        # A bare list: icalendar types c["..."] as any property type, most without .dt.
        events: list = [c for c in cal.subcomponents if c.name == "VEVENT"]
        master = events[shape.index]  # the same one that a change is written to
        times = event_times(master, tz)
        if times is None:
            return None
        start, end, _ = times
        first, last = master.get("DTSTART").dt, master.get("DTEND")
        start_tz = first.tzinfo if isinstance(first, datetime) else None
        end_tz = start_tz
        end_clamped = False
        if last is not None:
            end_tz = last.dt.tzinfo if isinstance(last.dt, datetime) else None
            stored = last.dt
            if isinstance(start, datetime):
                stored = (_local(stored, tz) if isinstance(stored, datetime)
                          else datetime.combine(stored, time(), tz))
                # timestamp() tells apart a time that comes twice, which < does not.
                end_clamped = cast(datetime, stored).timestamp() < start.timestamp()
            else:
                end_clamped = (stored.date() if isinstance(stored, datetime)
                               else stored) <= start
        return edits.CurrentEvent(
            title=" ".join(_first_text(master, "SUMMARY").split()), start=start, end=end,
            location=" ".join(_first_text(master, "LOCATION").split()),
            description=_first_text(master, "DESCRIPTION").replace("\r\n", "\n")
            .replace("\r", "\n"),
            start_tz=start_tz, end_tz=end_tz, repeats=shape.repeats,
            start_locked=shape.start_locked, attendees=shape.attendees,
            end_clamped=end_clamped)
    except Exception as e:  # like an item that a page can't show
        log.warning("can't edit event: %s", _err(e))
        return None


# What isoformat() writes for a date or a datetime (naive ones too, which older links
# carry), which is all the app puts in links. fromisoformat() reads more than that
# and differs by version: 20261127, 2026-W48-5 and a "Z" suffix from 3.11, T24:00:00
# and fractions of a second in the offset from 3.14. A value is checked against this
# first, so every supported version (3.10 and later) accepts the same ones.
_LINK_TIME_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](\.[0-9]{6})?"
    r"([+-]([01][0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9])?)?)?")


def parse_link_time(text: str) -> datetime:
    """Read a date or datetime in the form isoformat() writes; ValueError otherwise."""
    if not _LINK_TIME_RE.fullmatch(text):
        raise ValueError(f"not a date or time the app writes: {text!r}")
    return datetime.fromisoformat(text)


def _rid_text(comp, tz: tzinfo) -> str:
    """The occurrence's RECURRENCE-ID as event_detail() reads it back, or ''."""
    try:
        value = _local(comp.get("RECURRENCE-ID").dt, tz)
        return value.isoformat()
    except Exception:  # none, or one that can't be shown: link by start only
        return ""


def _this_and_future(comp) -> bool:
    """Whether a changed occurrence also changes the occurrences after it."""
    rid = comp.get("RECURRENCE-ID")
    return str(rid.params.get("RANGE", "")).upper() == "THISANDFUTURE"


def _not_after(rid, other, tz: tzinfo) -> bool:
    """rid <= other, for two dates or two datetimes; False for anything else,
    such as dates of different kinds or a RECURRENCE-ID that is a duration."""
    if isinstance(rid, datetime) and isinstance(other, datetime):
        return _local(rid, tz) <= _local(other, tz)
    if (isinstance(rid, date) and isinstance(other, date)
            and not isinstance(rid, datetime) and not isinstance(other, datetime)):
        return rid <= other
    return False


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
    completed_at: Optional[When]
    priority: int
    description: str
    overdue: bool
    item: str = ""
    editable: bool = False  # whether the page may offer to complete or reopen it
    rid: str = ""  # the occurrence shown, of a repeating task that is editable


def _task_when(comp, name: str) -> Optional[When]:
    """The date or date-time in a task's DUE or COMPLETED, or None if it has none.

    Raises ValueError for a value that is neither, such as a duration, a period or
    a time of day, or for a property given more than once.
    """
    prop = comp.get(name)
    if prop is None:
        return None
    if isinstance(prop, list):
        raise ValueError(f"{name} given more than once")
    value = getattr(prop, "dt", None)
    if not isinstance(value, date):  # datetime is a date too
        raise ValueError(f"{name} is not a date or date-time")
    return value


# A recurring task is searched from its start in windows that double from
# TASK_FIRST_WINDOW, up to TASK_SEARCH_AHEAD past now (or past a later start):
# long enough for the next 29 February of a yearly task.
TASK_FIRST_WINDOW = timedelta(days=31)
TASK_SEARCH_AHEAD = timedelta(days=5 * 366)
# Set on a VTODO without DUE: expansion gives every occurrence one.
_NO_DUE = "X-ROWV-NO-DUE"
# Set on a changed occurrence, to its position among the item's VTODOs, so that
# the occurrence a row shows says which VTODO describes it, if any does.
_SOURCE = "X-ROWV-SOURCE"


def _repeats(comp) -> bool:
    return "RRULE" in comp or "RDATE" in comp


def _done(comp) -> bool:
    return _text(comp, "STATUS").upper() == "COMPLETED" or comp.get("COMPLETED") is not None


def _cancelled(comp) -> bool:
    return _text(comp, "STATUS").upper() == "CANCELLED"


def _as_datetime(value: When, tz: tzinfo) -> datetime:
    # a time in an item's own VTIMEZONE is slow to convert, and an item can
    # have any number of changed occurrences
    _check_deadline()
    if isinstance(value, datetime):
        return cast(datetime, _local(value, tz))
    return datetime.combine(value, time(), tz)


def _check_dates(comp, tz: tzinfo) -> None:
    """ValueError for a DTSTART and DUE that recurring_ical_events would
    rewrite: it swaps a DUE before the DTSTART, turns a date next to a
    date-time into midnight UTC, and gives a floating time the other's zone.
    RFC 5545 allows none of these."""
    start = getattr(comp.get("DTSTART"), "dt", None)
    due = getattr(comp.get("DUE"), "dt", None)
    if not isinstance(start, date) or not isinstance(due, date):
        return
    timed = isinstance(start, datetime)
    if (timed != isinstance(due, datetime)
            or (timed and (cast(datetime, start).tzinfo is None) != (cast(datetime, due).tzinfo is None))
            or _as_datetime(due, tz) < _as_datetime(start, tz)):
        raise ValueError("DUE is before DTSTART or a different kind of value")


def _complete_override(override, master) -> None:
    """Give a changed occurrence that has no DTSTART or DUE, such as one that
    only sets STATUS, the dates of the occurrence it changes (only its start if
    it has its own DURATION). recurring_ical_events would otherwise take it to
    span 1970 to 2038."""
    if "DTSTART" in override or "DUE" in override:
        return
    rid = override["RECURRENCE-ID"].dt
    if "DTSTART" not in master:
        override.add("DUE", rid)
    else:
        override.add("DTSTART", rid)
        if "DUE" in master and "DURATION" not in override:
            override.add("DUE", rid + (master["DUE"].dt - master["DTSTART"].dt))
    for name in ("SUMMARY", "DESCRIPTION", "PRIORITY"):
        if name in master and name not in override:
            override[name] = master[name]


def _rdates(comp) -> Iterator[When]:
    """The dates and times in a component's RDATEs; of a period, its start."""
    rdates = comp.get("RDATE") or []
    for prop in rdates if isinstance(rdates, list) else [rdates]:
        for entry in prop.dts:
            yield entry.dt[0] if isinstance(entry.dt, tuple) else entry.dt


def _goes_on(master, anchor: datetime, last: datetime, tz: tzinfo) -> bool:
    """Whether an RDATE or RRULE of ``master`` has a date after ``last``. An
    UNTIL after ``last`` counts as one."""
    if any(_as_datetime(value, tz) > last for value in _rdates(master)):
        return True
    rules = master.get("RRULE") or []
    for rule in rules if isinstance(rules, list) else [rules]:
        if rule.get("UNTIL"):
            if _as_datetime(rule["UNTIL"][0], tz) > last:
                return True
        elif not rule.get("COUNT"):
            return True
        elif dateutil.rrule.rrulestr(rule.to_ical().decode(), dtstart=anchor).after(last):
            return True
    return False


def _series_state(cal: icalendar.Calendar, master, tz: tzinfo, now: datetime):
    """The occurrence that stands for the recurring task ``master``: the earliest
    that is neither completed nor cancelled, else the latest completed one, else
    None (all cancelled or removed). Raises ExpansionLimit if none is open in
    the searched years although the series goes on after them, and ValueError
    for dates that can't be expanded as written."""
    _check_deadline()
    start = master.get("DTSTART", master.get("DUE"))
    if start is None:
        raise ValueError("no DTSTART or DUE to repeat from")
    anchor = _as_datetime(start.dt, tz)
    uid = str(master.get("UID", ""))
    for index, comp in enumerate(cal.walk("VTODO")):
        comp.pop(_SOURCE, None)
        if "RECURRENCE-ID" in comp:
            comp[_SOURCE] = str(index)
    # A bare list: icalendar types c["..."] as any property type, most without .dt.
    comps: list = [c for c in cal.walk("VTODO") if str(c.get("UID", "")) == uid]
    overrides = [c for c in comps if c.get("RECURRENCE-ID") is not None]
    for comp in comps:
        _check_dates(comp, tz)
    for comp in overrides:
        _complete_override(comp, master)
    for comp in comps:
        comp.pop(_NO_DUE, None)
        if "DUE" not in comp:
            comp[_NO_DUE] = "1"
    # Expand this series only: another one's changes haven't been completed.
    series = cal.copy()  # keeps the calendar's own properties
    series.subcomponents = comps

    def when(comp) -> datetime:
        return _as_datetime(comp.get("DTSTART", comp.get("DUE")).dt, tz)

    first = min(anchor, datetime(1900, 1, 1, tzinfo=tz)) - timedelta(days=1)
    # Also past every changed occurrence, however far it was moved.
    last = max([anchor, now] + [when(c) for c in overrides
                                if "DTSTART" in c or "DUE" in c]) + TASK_SEARCH_AHEAD
    # Once the latest RANGE=THISANDFUTURE change is completed or cancelled, so is
    # every later occurrence without its own change: stop after the last change.
    ended = False
    future = [c for c in overrides if _this_and_future(c)]
    if future:
        latest = max(future, key=lambda c: _as_datetime(c["RECURRENCE-ID"].dt, tz))
        ended = _done(latest) or _cancelled(latest)
        if ended:
            changed = [_as_datetime(c[name].dt, tz) for c in overrides
                       for name in ("RECURRENCE-ID", "DTSTART", "DUE") if name in c]
            last = min(last, max(changed) + timedelta(days=1))
    window = TASK_FIRST_WINDOW
    while True:
        end = last if last - anchor <= window else anchor + window
        found = [c for c in _occurrences(series, first, end, "VTODO") if not _cancelled(c)]
        still_open = [c for c in found if not _done(c)]
        if still_open or end == last:
            break
        window *= 2
    if not still_open and not ended and _goes_on(master, anchor, last, tz):
        raise ExpansionLimit("no open occurrence in the searched years")
    # Moved occurrences can share a time, and the library's order for them varies
    # from one parse to the next: the original date decides, so that the page and
    # a change to it choose the same one.
    def place(comp) -> tuple[datetime, datetime]:
        return when(comp), _as_datetime(comp["RECURRENCE-ID"].dt, tz)

    chosen = (min(still_open, key=place) if still_open
              else max(found, key=place, default=None))
    if chosen is not None and _NO_DUE in chosen:
        chosen.pop("DUE", None)
    return chosen


def _task(comp, tz: tzinfo, now: datetime) -> Task:
    """The row for one VTODO. ValueError or OverflowError for a DUE or
    COMPLETED that can't be shown."""
    due = _task_when(comp, "DUE")
    completed_at = _task_when(comp, "COMPLETED")
    completed = _done(comp)
    # a time near year 1 or 9999 can't be shown in every time zone
    due = _local(due, tz) if due is not None else None
    completed_at = _local(completed_at, tz) if completed_at is not None else None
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
    return Task(summary=_text(comp, "SUMMARY", "(no title)"), due=due, completed=completed,
                completed_at=completed_at, priority=priority,
                description=_text(comp, "DESCRIPTION"), overdue=overdue and not completed)


def _one_task(cal: icalendar.Calendar, todos: list) -> bool:
    """Whether the item's VTODOs all sit directly in the calendar and are one
    task: one without RECURRENCE-ID and changed occurrences of it."""
    direct = {id(part) for part in cal.subcomponents}
    return (all(id(todo) in direct for todo in todos)
            and sum("RECURRENCE-ID" not in todo for todo in todos) == 1
            and len({str(todo.get("UID", "")) for todo in todos}) == 1)


def _takes_changes(cal: icalendar.Calendar, todos: list) -> bool:
    """Whether a repeating task in this item can be changed, as far as the other
    VTODOs go. It looks at all of them: ask once per item, not once per row."""
    # A change "to this and all later occurrences" also describes later ones,
    # which a new changed occurrence copied from the series would not take over.
    # A RECURRENCE-ID given twice can't be read.
    return _one_task(cal, todos) and not any(
        "RECURRENCE-ID" in t and (isinstance(t["RECURRENCE-ID"], list) or _this_and_future(t))
        for t in todos)


def _written_as(value: When, like: When) -> When:
    """``value`` as the same kind of date or time as ``like``, and in its zone, to
    be written the way ``like`` is. ValueError if it can't be."""
    if not isinstance(like, datetime):
        if isinstance(value, datetime):
            raise ValueError("a time in a series of dates")
        return value
    if not isinstance(value, datetime) or (value.tzinfo is None) != (like.tzinfo is None):
        raise ValueError("not the kind of time the series has")
    return value if like.tzinfo is None else value.astimezone(like.tzinfo)


def _has_times(master) -> bool:
    """Whether an RDATE or RRULE of a series gives times of day, rather than
    only dates."""
    if any(isinstance(value, datetime) for value in _rdates(master)):
        return True
    rules = master.get("RRULE") or []
    return any(any(part in rule for part in ("BYHOUR", "BYMINUTE", "BYSECOND"))
               or str(rule.get("FREQ", [""])[0]).upper() in ("HOURLY", "MINUTELY", "SECONDLY")
               for rule in (rules if isinstance(rules, list) else [rules]))


def _change_target(cal: icalendar.Calendar, master, shown,
                   tz: tzinfo) -> Optional[edits.Occurrence]:
    """Where a change to the row that shows ``shown`` for the recurring task
    ``master`` goes, or None if the web app can't make it. Only for an item that
    _takes_changes()."""
    if shown is master:  # a completed series
        return edits.Occurrence(
            "", next(i for i, t in enumerate(cal.walk("VTODO")) if t is master))
    rid = _rid_text(shown, tz)
    if not rid:
        return None
    start, due = master.get("DTSTART"), master.get("DUE")
    anchor = master.get("DTSTART", due).dt
    # In a series of dates, expansion turns a time into its date, which a changed
    # occurrence for that date, old or new, would then not replace.
    if not isinstance(anchor, datetime) and _has_times(master):
        return None
    if _SOURCE in shown:
        return edits.Occurrence(rid, int(shown[_SOURCE]))
    try:
        return edits.Occurrence(
            rid, None,
            recurrence_id=_written_as(shown["RECURRENCE-ID"].dt, anchor),
            start=None if start is None else _written_as(shown["DTSTART"].dt, start.dt),
            due=None if due is None else _written_as(shown["DUE"].dt, due.dt))
    except (ValueError, OverflowError):
        return None


def _repeating_row(cal: icalendar.Calendar, master, takes_changes: bool, tz: tzinfo,
                   now: datetime, deadline: Optional[float]
                   ) -> tuple[Optional[Task], Optional[edits.Occurrence]]:
    """The row for the recurring task ``master``, None to leave it out, and where
    a change to that row goes, None if the web app can't make one. Raises if the
    occurrences can't be worked out. ``takes_changes`` is _takes_changes() of the
    item."""
    with _item_deadline(deadline):
        _check_deadline()  # a completed series has no search that would check it
        # A completed series is completed, whatever its occurrences say.
        shown = master if _done(master) else _series_state(cal, master, tz, now)
        if shown is None:
            return None, None
        target = _change_target(cal, master, shown, tz) if takes_changes else None
        return _task(shown, tz, now), target


def task_occurrence(item: str, ics: str, tz: tzinfo, now: datetime,
                    deadline: float) -> Optional[edits.Occurrence]:
    """The occurrence that a change to the item's recurring task is for: the one
    its row shows on a page made with the same ``tz`` and ``now``.

    None for an item without a recurring task, which is changed as it is.
    edits.NotEditable if the page offers no change for the series.
    """
    cal = _parse(ics)
    if cal is None:
        return None
    master = next((t for t in cal.walk("VTODO") if "RECURRENCE-ID" not in t), None)
    if master is None or not _repeats(master):
        return None
    target = None
    if not _cancelled(master):
        try:
            takes_changes = _takes_changes(cal, cal.walk("VTODO"))
            target = _repeating_row(cal, master, takes_changes, tz, now, deadline)[1]
        except Exception as e:
            log.warning("can't work out the occurrences of the task in %s: %s",
                        log_safe(item), _err(e))
    if target is None:
        raise edits.NotEditable("this repeating task can't be changed")
    return target


def parse_tasks(items: Iterable[tuple[str, str]], tz: tzinfo, now: datetime,
                deadline: Optional[float] = None,
                skipped: Optional[Skipped] = None) -> list[Task]:
    """One row per task; a recurring task shows one of its occurrences.

    Pass the same page_deadline() to every call for a page. A series whose
    occurrences can't be worked out, because of a limit above or anything else,
    is shown with the series' own data and counted in skipped.items, as is
    every task that is left out as unreadable.
    """
    if skipped is None:
        skipped = Skipped()
    tasks = []
    for item, ics in items:
        cal = _parse(ics)
        if cal is None:
            skipped.items += 1
            continue
        todos = cal.walk("VTODO")
        # A change goes to the VTODO directly under VCALENDAR: with a second one,
        # nested or not, a row's button could change another task than the row's.
        # For a repeating task, _takes_changes() and _change_target() decide instead.
        editable = (len(todos) == 1 and any(part is todos[0] for part in cal.subcomponents)
                    and "RECURRENCE-ID" not in todos[0])
        takes_changes = _takes_changes(cal, todos)
        for comp in todos:
            if comp.get("RECURRENCE-ID") is not None or _cancelled(comp):
                continue
            task: Optional[Task]
            try:
                task = _task(comp, tz, now)
            except ValueError as e:
                log.warning("skipping task in %s: %s", log_safe(item), _err(e))
                skipped.items += 1
                continue
            except OverflowError as e:
                log.warning("skipping task in %s, date out of range: %s",
                            log_safe(item), _err(e))
                skipped.items += 1
                continue
            target, can_change = None, editable
            if _repeats(comp):
                can_change = False
                try:
                    task, target = _repeating_row(cal, comp, takes_changes, tz, now, deadline)
                except Exception as e:  # keep the row, as the series itself has it
                    log.warning("can't work out the occurrences of the task in %s: %s",
                                log_safe(item), _err(e))
                    skipped.items += 1
            if task is not None:
                if target is not None:
                    can_change, task.rid = True, target.rid
                task.item, task.editable = item, can_change
                tasks.append(task)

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
