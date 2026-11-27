from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from radicale_oauth_webview.web import calview
from radicale_oauth_webview.web.dav import Collection

NY = ZoneInfo("America/New_York")
COLL = Collection("c1", "/alice/c1/", "Home", "#ff0000", True, False, False)


def ics(*events: str) -> str:
    body = "\n".join(events)
    return f"BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:test\n{body}\nEND:VCALENDAR\n".replace("\n", "\r\n")


def vevent(uid, summary, start, end=None, extra=""):
    lines = [f"BEGIN:VEVENT", f"UID:{uid}", "DTSTAMP:20260101T000000Z", f"SUMMARY:{summary}", start]
    if end:
        lines.append(end)
    if extra:
        lines.append(extra)
    lines.append("END:VEVENT")
    return "\n".join(lines)


def expand(items, first=date(2026, 11, 1), last=date(2026, 12, 31)):
    start = datetime.combine(first, datetime.min.time(), NY)
    end = datetime.combine(last, datetime.min.time(), NY)
    return calview.expand_events(items, COLL, start, end, NY)


def test_utc_event_converted_to_local():
    [e] = expand([("a.ics", ics(vevent("a", "Call", "DTSTART:20261127T150000Z", "DTEND:20261127T160000Z")))])
    assert not e.all_day
    assert e.start == datetime(2026, 11, 27, 10, 0, tzinfo=NY)
    assert e.days_between(date(2026, 11, 1), date(2026, 11, 30)) == [date(2026, 11, 27)]


def test_floating_time_is_local():
    [e] = expand([("a.ics", ics(vevent("a", "Gym", "DTSTART:20261127T070000", "DTEND:20261127T080000")))])
    assert e.start.hour == 7 and e.start.tzinfo == NY


def test_multi_day_all_day_event_spans_days():
    [e] = expand([("a.ics", ics(vevent("a", "Trip", "DTSTART;VALUE=DATE:20261128",
                                       "DTEND;VALUE=DATE:20261201")))])
    assert e.all_day
    assert e.days_between(date(2026, 11, 1), date(2026, 12, 31)) == [
        date(2026, 11, 28), date(2026, 11, 29), date(2026, 11, 30)]


def test_weekly_recurrence_with_exdate_and_override():
    item = ics(
        vevent("r", "Standup", "DTSTART;TZID=America/New_York:20261102T090000",
               "DTEND;TZID=America/New_York:20261102T091500",
               "RRULE:FREQ=WEEKLY;COUNT=4\nEXDATE;TZID=America/New_York:20261109T090000"),
        vevent("r", "Standup (moved)", "DTSTART;TZID=America/New_York:20261117T100000",
               "DTEND;TZID=America/New_York:20261117T101500",
               "RECURRENCE-ID;TZID=America/New_York:20261116T090000"))
    events = sorted(expand([("r.ics", item)]), key=lambda e: e.start)
    assert [(e.start.date(), e.summary) for e in events] == [
        (date(2026, 11, 2), "Standup"),
        (date(2026, 11, 17), "Standup (moved)"),
        (date(2026, 11, 23), "Standup"),
    ]
    assert all(e.recurring for e in events)


def test_malformed_item_is_skipped():
    good = ("g.ics", ics(vevent("g", "Ok", "DTSTART:20261110T120000Z")))
    assert [e.summary for e in expand([("bad.ics", "not ical"), good])] == ["Ok"]


def test_month_grid_shape_and_week_start():
    for week_start in (0, 6):
        start, end = calview.month_bounds(2026, 11, week_start)
        assert start.weekday() == week_start
        assert (end - start).days % 7 == 0
        assert start <= date(2026, 11, 1) and end > date(2026, 11, 30)
    weeks = calview.build_month(2026, 11, 6, [], date(2026, 11, 27))
    assert all(len(w) == 7 for w in weeks)
    today = [d for w in weeks for d in w if d.is_today]
    assert [d.date for d in today] == [date(2026, 11, 27)]
    assert calview.weekday_headers(6)[0] == "Sun"


def test_month_grid_places_and_sorts_events():
    items = [("a.ics", ics(vevent("a", "Late", "DTSTART:20261127T220000Z"))),
             ("b.ics", ics(vevent("b", "Early", "DTSTART:20261127T130000Z"))),
             ("c.ics", ics(vevent("c", "Holiday", "DTSTART;VALUE=DATE:20261127")))]
    weeks = calview.build_month(2026, 11, 6, expand(items), date(2026, 11, 27))
    day = next(d for w in weeks for d in w if d.date == date(2026, 11, 27))
    assert [e.summary for e in day.events] == ["Holiday", "Early", "Late"]


def test_event_detail_shows_clicked_occurrence():
    item = ics(vevent("r", "Standup", "DTSTART;TZID=America/New_York:20261102T090000",
                      "DTEND;TZID=America/New_York:20261102T091500", "RRULE:FREQ=WEEKLY"))
    d = calview.event_detail(item, NY, "2026-11-23T09:00:00-05:00")
    assert d.recurring and d.start == datetime(2026, 11, 23, 9, 0, tzinfo=NY)
    assert d.end - d.start == timedelta(minutes=15)


def test_tasks_sorted_and_flagged():
    now = datetime(2026, 11, 27, 12, 0, tzinfo=NY)
    def todo(uid, summary, extra):
        return f"BEGIN:VTODO\nUID:{uid}\nDTSTAMP:20260101T000000Z\nSUMMARY:{summary}\n{extra}\nEND:VTODO"
    items = [
        ("1.ics", ics(todo("1", "Later", "DUE;VALUE=DATE:20261205"))),
        ("2.ics", ics(todo("2", "Late", "DUE;VALUE=DATE:20261120"))),
        ("3.ics", ics(todo("3", "Whenever", "PRIORITY:1"))),
        ("4.ics", ics(todo("4", "Done", "STATUS:COMPLETED\nCOMPLETED:20261126T100000Z"))),
        ("5.ics", ics(todo("5", "Dropped", "STATUS:CANCELLED"))),
    ]
    tasks = calview.parse_tasks(items, NY, now)
    assert [t.summary for t in tasks if not t.completed] == ["Late", "Later", "Whenever"]
    assert [t.summary for t in tasks if t.completed] == ["Done"]
    assert next(t for t in tasks if t.summary == "Late").overdue
    assert not next(t for t in tasks if t.summary == "Later").overdue
