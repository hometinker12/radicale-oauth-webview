import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from importlib.metadata import version
from pathlib import Path
from zoneinfo import ZoneInfo

import icalendar
import pytest
import vobject
from dateutil.rrule import rrulestr
from packaging.requirements import Requirement
from radicale.item import read_components

from radicale_oauth_webview.web import calview, edits, icaledit
from radicale_oauth_webview.web.dav import Collection

NY = ZoneInfo("America/New_York")
COLL = Collection("c1", "/alice/c1/", "Home", "#ff0000", True, False, False)


def ics(*events: str) -> str:
    body = "\n".join(events)
    return f"BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:test\n{body}\nEND:VCALENDAR\n".replace("\n", "\r\n")


def vevent(uid, summary, start, end=None, extra=""):
    lines = ["BEGIN:VEVENT", f"UID:{uid}", "DTSTAMP:20260101T000000Z", f"SUMMARY:{summary}", start]
    if end:
        lines.append(end)
    if extra:
        lines.append(extra)
    lines.append("END:VEVENT")
    return "\n".join(lines)


def expand(items, first=date(2026, 11, 1), last=date(2026, 12, 31), **kwargs):
    start = datetime.combine(first, datetime.min.time(), NY)
    end = datetime.combine(last, datetime.min.time(), NY)
    return calview.expand_events(items, COLL, start, end, NY, **kwargs)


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


RIE_VERSION = tuple(map(int, re.findall(r"\d+", version("recurring-ical-events"))[:3]))
GOOD = ("g.ics", ics(vevent("g", "Ok", "DTSTART:20261110T120000Z")))
ALL_YEARDAYS = ",".join(str(d) for d in range(1, 367))
MINUTES = f"BYHOUR={','.join(map(str, range(24)))};BYMINUTE={','.join(map(str, range(60)))}"
ALL_TIMES = (f"BYHOUR={','.join(map(str, range(24)))};BYMINUTE={','.join(map(str, range(60)))};"
             f"BYSECOND={','.join(map(str, range(60)))}")
# dateutil looks for a February 31st day by day until the year 9999 (several
# seconds) without ever producing a date.
SPIN = ("spin.ics", ics(vevent("s", "Spin", "DTSTART:20261101T000000Z",
                               extra="RRULE:FREQ=SECONDLY;BYMONTH=2;BYMONTHDAY=31")))


RANGE = (datetime(2026, 11, 1, tzinfo=NY), datetime(2026, 12, 31, tzinfo=NY))


def test_rule_that_never_matches_stops_at_deadline(caplog, monkeypatch):
    monkeypatch.setattr(calview, "ITEM_SECONDS", 0.2)
    started = time.monotonic()
    assert [e.summary for e in expand([SPIN, GOOD])] == ["Ok"]
    assert time.monotonic() - started < 3
    assert "skipping item spin.ics: recurrence took too long to expand" in caplog.text


def test_weekly_monthly_and_yearly_rules_that_never_match_stop_at_deadline(caplog, monkeypatch):
    # Each frequency asks dateutil for its own kind of period.
    items = [(f"{freq}.ics", ics(vevent(freq, freq, "DTSTART:20261101T000000Z",
                                        extra=f"RRULE:FREQ={freq};BYMONTH=2;BYMONTHDAY=31")))
             for freq in ("WEEKLY", "MONTHLY", "YEARLY")]
    monkeypatch.setattr(calview, "ITEM_SECONDS", 0.01)
    assert expand(items) == []
    for freq in ("WEEKLY", "MONTHLY", "YEARLY"):
        assert f"skipping item {freq}.ics: recurrence took too long to expand" in caplog.text


def test_slow_search_within_passes_stops_at_deadline(caplog, monkeypatch):
    # One pass per day, each searching about 86,400 seconds for the next
    # midnight: about 20 seconds of work from 2020 to the range.
    slow = ("slow.ics", ics(vevent("w", "Slow", "DTSTART:20200101T000000Z",
                                   extra="RRULE:FREQ=SECONDLY;BYHOUR=0;BYMINUTE=0;BYSECOND=0")))
    monkeypatch.setattr(calview, "ITEM_SECONDS", 0.2)
    started = time.monotonic()
    assert [e.summary for e in expand([slow, GOOD])] == ["Ok"]
    assert time.monotonic() - started < 3
    assert "skipping item slow.ics: recurrence took too long to expand" in caplog.text


def test_huge_period_is_refused_before_it_is_built(caplog):
    # One yearly pass would build 365 days x 1,440 times before it could check
    # the deadline again.
    bomb = ("bomb.ics", ics(vevent("b", "Bomb", "DTSTART:20261231T235900Z",
                                   extra=f"RRULE:FREQ=YEARLY;BYYEARDAY={ALL_YEARDAYS};{MINUTES}")))
    after = ("a.ics", ics(vevent("a", "After", "DTSTART:20270102T120000Z", extra="RRULE:FREQ=DAILY")))
    events = expand([bomb, after], first=date(2027, 1, 1), last=date(2027, 1, 3))
    assert [e.summary for e in events] == ["After"]
    assert "skipping item bomb.ics: recurrence builds too many dates per period" in caplog.text


def test_rules_with_too_many_times_are_refused_before_they_are_built(caplog):
    # dateutil builds every BYHOUR x BYMINUTE x BYSECOND time when it builds
    # the rule: 86,400 for one line, and it adds up over distinct lines.
    full = ("full.ics", ics(vevent("f", "Full", "DTSTART:20261101T000000Z",
                                   extra=f"RRULE:FREQ=YEARLY;{ALL_TIMES}")))
    lines = "\n".join(f"RRULE:FREQ=YEARLY;COUNT={n};{MINUTES}" for n in range(1, 15))  # 14 x 1,440
    many = ("many.ics", ics(vevent("m", "Many", "DTSTART:20261101T000000Z", extra=lines)))
    assert [e.summary for e in expand([full, many, GOOD])] == ["Ok"]
    assert "skipping item full.ics: recurrence rules have too many times of day" in caplog.text
    assert "skipping item many.ics: recurrence rules have too many times of day" in caplog.text


def test_rules_built_under_a_deadline_are_not_cached():
    # A cached rule replays its dates without new passes, where the deadline
    # is checked; recurring_ical_events (3.8.2 through 3.10.3 at
    # least) walks the master rule again for some overrides.
    with calview._item_deadline(None):
        assert rrulestr("FREQ=DAILY", dtstart=datetime(2026, 1, 1), cache=True)._cache is None
    assert rrulestr("FREQ=DAILY", dtstart=datetime(2026, 1, 1), cache=True)._cache == []


def vtimezone(tzid, *rules):
    blocks = [f"BEGIN:{kind}\nDTSTART:19700101T000000\nTZOFFSETFROM:{frm}\nTZOFFSETTO:{to}\n"
              f"RRULE:{rule}\nEND:{kind}" for kind, frm, to, rule in rules]
    return "\n".join([f"BEGIN:VTIMEZONE\nTZID:{tzid}", *blocks, "END:VTIMEZONE"])


def test_rules_cached_elsewhere_are_never_interrupted(monkeypatch):
    # dateutil holds a cached rule's lock while extending its cache and doesn't
    # release it when that raises, so the next use would hang.
    rule = rrulestr("FREQ=DAILY", dtstart=datetime(2000, 1, 1), cache=True)
    monkeypatch.setattr(calview, "ITEM_SECONDS", -1)
    with calview._item_deadline(None):
        assert rule.before(datetime(2026, 1, 1)) == datetime(2025, 12, 31)
    done = []
    worker = threading.Thread(target=lambda: done.append(rule.before(datetime(2026, 6, 1))), daemon=True)
    worker.start()
    worker.join(10)
    assert done == [datetime(2026, 5, 31)]


def test_cached_rule_sets_are_never_interrupted(monkeypatch):
    # The same for a cached rule set, which is what icalendar builds for each
    # VTIMEZONE (its member rules are not cached themselves).
    rules = rrulestr("FREQ=DAILY", dtstart=datetime(2000, 1, 1), forceset=True, cache=True)
    monkeypatch.setattr(calview, "ITEM_SECONDS", -1)
    with calview._item_deadline(None):
        assert rules.before(datetime(2026, 1, 1)) == datetime(2025, 12, 31)
    done = []
    worker = threading.Thread(target=lambda: done.append(rules.before(datetime(2026, 6, 1))), daemon=True)
    worker.start()
    worker.join(10)
    assert done == [datetime(2026, 5, 31)]


def test_time_zone_rules_are_never_interrupted(monkeypatch):
    # icalendar keeps the time zone it builds from a VTIMEZONE for the whole
    # process. Using it for the first time after the deadline has passed must
    # not leave its lock held.
    tz = vtimezone("Test Custom Zone Lock",
                   ("STANDARD", "+0200", "+0100", "FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU"),
                   ("DAYLIGHT", "+0100", "+0200", "FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU"))
    cal = calview._parse(ics(tz, vevent("l", "Zoned", "DTSTART;TZID=Test Custom Zone Lock:20261110T120000")))
    zone = cal.walk("VEVENT")[0]["DTSTART"].dt.tzinfo
    monkeypatch.setattr(calview, "ITEM_SECONDS", -1)
    with calview._item_deadline(None):
        assert datetime(2030, 6, 1, tzinfo=zone).utcoffset() == timedelta(hours=2)
    done = []
    worker = threading.Thread(target=lambda: done.append(datetime(2031, 1, 1, tzinfo=zone).utcoffset()),
                              daemon=True)
    worker.start()
    worker.join(10)
    assert done == [timedelta(hours=1)]


def test_page_deadline_cuts_into_an_item(caplog, monkeypatch):
    # Only the page deadline can stop SPIN here; without it SPIN runs for
    # several seconds and then ends without a warning.
    monkeypatch.setattr(calview, "ITEM_SECONDS", 60)
    started = time.monotonic()
    events = calview.expand_events([SPIN, GOOD], COLL, *RANGE, NY, time.monotonic() + 0.2)
    assert time.monotonic() - started < 5
    assert events == []
    assert "skipping item spin.ics: recurrence took too long to expand" in caplog.text


def test_building_occurrences_checks_the_deadline(caplog, monkeypatch):
    # An override without its master makes no rule or RDATE walk; only the
    # occurrence loop sees the deadline.
    orphan = ("orphan.ics", ics(vevent("o", "Orphan", "DTSTART:20261110T120000Z",
                                       extra="RECURRENCE-ID:20261110T120000Z")))
    assert len(expand([orphan])) == 1
    monkeypatch.setattr(calview, "ITEM_SECONDS", -1)
    assert expand([orphan]) == []
    assert "skipping item orphan.ics: recurrence took too long to expand" in caplog.text


def test_custom_time_zone_is_used():
    tz = vtimezone("Test Custom Zone A",
                   ("STANDARD", "+0200", "+0100", "FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU"),
                   ("DAYLIGHT", "+0100", "+0200", "FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU"))
    item = ("tz.ics", ics(tz, vevent("t", "Zoned", "DTSTART;TZID=Test Custom Zone A:20261110T120000")))
    [e] = expand([item])
    assert e.start == datetime(2026, 11, 10, 6, 0, tzinfo=NY)  # 11:00 UTC


def test_time_zone_definitions_are_not_shared_between_items():
    def item(tzid, offset, extra=""):
        tz = "\n".join(["BEGIN:VTIMEZONE", "TZID:" + tzid, "BEGIN:STANDARD",
                        "DTSTART:19700101T000000", "TZOFFSETFROM:" + offset,
                        "TZOFFSETTO:" + offset, "END:STANDARD", "END:VTIMEZONE"])
        return ("tz.ics", ics(tz, vevent("t", "Zoned", f"DTSTART;TZID={tzid}:20261110T120000",
                                                  extra=extra)))

    def utc_hour(tzid, offset):
        [e] = expand([item(tzid, offset)])
        return e.start.astimezone(timezone.utc).hour

    assert utc_hour("Shared Zone C", "+0300") == 9      # alice defines it first
    assert utc_hour("Shared Zone C", "+0500") == 7      # bob's own definition applies
    assert utc_hour("Europe/Berlin", "+0900") == 11     # IANA rules, not the item's
    # A weekly series in the item's own zone expands, and shows in detail, with it.
    weekly = item("Shared Zone C", "+0500", "RRULE:FREQ=WEEKLY")
    events = expand([weekly])
    assert len(events) > 3
    assert {e.start.astimezone(timezone.utc).hour for e in events} == {7}
    d = calview.event_detail(weekly[1], NY, events[1].start.isoformat())
    assert d.recurring and d.start == events[1].start
    # And an item that only names the zone does not get alice's definition.
    named = ("n.ics", ics(vevent("n", "Named", "DTSTART;TZID=Shared Zone C:20261110T120000")))
    [e] = expand([named])
    assert e.start == datetime(2026, 11, 10, 12, 0, tzinfo=NY)  # unknown zone: shown as local


def test_folded_rule_lines_count_towards_rule_times(caplog):
    # Counted on the parsed rules, so they are read the way icalendar reads them.
    folded_line = f"RRULE:FREQ=YEARLY;{ALL_TIMES}"
    folded_line = "\n ".join(folded_line[i:i + 70] for i in range(0, len(folded_line), 70))
    folded = ("folded.ics", ics(vevent("f", "Folded", "DTSTART:20261101T000000Z", extra=folded_line)))
    assert [e.summary for e in expand([folded, GOOD])] == ["Ok"]
    assert "skipping item folded.ics: recurrence rules have too many times of day" in caplog.text


@pytest.mark.skipif(RIE_VERSION < (3, 4), reason="older recurring_ical_events ignores THISANDFUTURE")
def test_dates_handed_to_recurring_ical_events_check_the_deadline(caplog, monkeypatch):
    # dateutil's between() returns a finished list, quickly here; then
    # recurring_ical_events works on each date once per THISANDFUTURE
    # override. One moved 150 days back widens the span it asks for, and the
    # series starts before the shown range, so most of these dates build no
    # occurrence that would check the deadline: without the check, several
    # seconds pass before the 2,000-occurrence limit stops the item. The first
    # 969 dates and those from about 21,600 on build occurrences; the spy lets
    # the deadline pass in the stretch between, so only the check on
    # handed-out dates can stop the item there.
    def at(d):
        return d.strftime("%Y%m%dT%H%M%SZ")
    first, step = datetime(2026, 10, 25), timedelta(minutes=10)
    core = vevent("u", "Core", f"DTSTART:{at(first)}", extra="RRULE:FREQ=MINUTELY;INTERVAL=10")
    mods = [vevent("u", "M", f"DTSTART:{at(first + k * step)}",
                   extra=f"RECURRENCE-ID;RANGE=THISANDFUTURE:{at(first + k * step)}")
            for k in range(1, 2001)]
    moved = first + 2001 * step
    mods.append(vevent("u", "Moved", f"DTSTART:{at(moved - timedelta(days=150))}",
                       extra=f"RECURRENCE-ID;RANGE=THISANDFUTURE:{at(moved)}"))
    item = ("moved.ics", ics(core, *mods))
    fired = []
    checked = calview._checked

    def spy(dates):
        try:
            for n, value in enumerate(checked(dates)):
                if n == 5000:  # among the dates that build no occurrence
                    calview._limit.deadline = time.monotonic() - 1
                yield value
        except calview.ExpansionLimit:
            fired.append(True)
            raise

    monkeypatch.setattr(calview, "_checked", spy)
    monkeypatch.setattr(calview, "ITEM_SECONDS", 60)
    assert expand([item]) == []
    assert fired == [True]  # stopped while handing out dates, not later
    assert "skipping item moved.ics: recurrence took too long to expand" in caplog.text


@pytest.mark.skipif(RIE_VERSION < (3, 8, 2),
                    reason="older recurring_ical_events doesn't walk the RDATEs again")
def test_rdate_walks_check_the_deadline(caplog, monkeypatch):
    # The master has only RDATEs; recurring_ical_events walks them again for
    # each override that has its own RRULE and a lower SEQUENCE. Nothing here
    # is in the shown range, so no occurrence is built to check the deadline.
    rdates = ",".join(f"2000{m:02d}{d:02d}T{h:02d}0000" for m in range(1, 13)
                      for d in range(1, 29) for h in range(0, 24, 4))
    master = vevent("r", "Rdates", "DTSTART:20000101T000000", extra=f"SEQUENCE:5\nRDATE:{rdates}")
    overrides = [vevent("r", "Moved", f"DTSTART:2025{m:02d}{d:02d}T120000",
                        extra=f"RECURRENCE-ID:2025{m:02d}{d:02d}T000000\nSEQUENCE:1\nRRULE:FREQ=DAILY;COUNT=1")
                 for m in range(1, 13) for d in range(1, 29)]
    item = ("rdates.ics", ics(master, *overrides))
    monkeypatch.setattr(calview, "ITEM_SECONDS", 0.05)
    assert expand([item]) == []
    assert "skipping item rdates.ics: recurrence took too long" in caplog.text


def test_many_set_positions_are_refused(caplog):
    # Each BYSETPOS value rescans all days of every year until 9999.
    setpos = ("setpos.ics", ics(vevent("p", "Setpos", "DTSTART:20261101T000000Z",
                                       extra="RRULE:FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=31;"
                                             f"BYSETPOS={ALL_YEARDAYS}")))
    assert [e.summary for e in expand([setpos, GOOD])] == ["Ok"]
    assert "skipping item setpos.ics: recurrence builds too many dates per period" in caplog.text


def test_too_many_occurrences_skips_item(caplog):
    many = ("many.ics", ics(vevent("m", "Many", "DTSTART:20261110T000000Z",
                                   extra=f"RRULE:FREQ=MINUTELY;COUNT={calview.MAX_OCCURRENCES + 1}")))
    exact = ("exact.ics", ics(vevent("x", "Exact", "DTSTART:20261120T000000Z",
                                     extra=f"RRULE:FREQ=MINUTELY;COUNT={calview.MAX_OCCURRENCES}")))
    events = expand([many, exact])
    assert {e.summary for e in events} == {"Exact"}
    assert len(events) == calview.MAX_OCCURRENCES
    assert f"skipping item many.ics: more than {calview.MAX_OCCURRENCES} occurrences" in caplog.text


def test_passed_page_deadline_skips_every_item(caplog, monkeypatch):
    weekly = ("w.ics", ics(vevent("w", "Weekly", "DTSTART:20261102T120000Z", extra="RRULE:FREQ=WEEKLY")))
    start = datetime.combine(date(2026, 11, 1), datetime.min.time(), NY)
    end = datetime.combine(date(2026, 12, 1), datetime.min.time(), NY)
    # A second in the past: Windows clocks before Python 3.13 tick every 15 ms.
    passed = time.monotonic() - 1
    bad = ("bad.ics", "not ical")
    skipped = calview.Skipped()
    assert calview.expand_events([weekly, GOOD, bad], COLL, start, end, NY, passed,
                                 skipped) == []
    assert skipped.items == 3
    calview.expand_events([weekly, GOOD], COLL, start, end, NY, passed, skipped)
    assert skipped.items == 5  # one object adds up every calendar of a page
    # Skipped before they are even parsed, with one warning.
    assert "page took too long to expand, skipping 3 items from w.ics" in caplog.text
    assert "unparsable" not in caplog.text
    # The count is of the items left when the deadline passes.
    caplog.clear()
    with_deadline = calview._item_deadline
    calls = []

    def first_item_uses_up_the_page(page):
        calls.append(page)
        return with_deadline(page)

    monkeypatch.setattr(calview, "_item_deadline", first_item_uses_up_the_page)
    soon = time.monotonic() + 1
    skipped = calview.Skipped()
    calview.expand_events([SPIN, weekly, GOOD, bad], COLL, start, end, NY, soon, skipped)
    assert len(calls) == 1
    assert skipped.items == 4  # the one that used up the time, and the three after it
    assert "page took too long to expand, skipping 3 items from w.ics" in caplog.text
    assert len(calview.expand_events([weekly, GOOD], COLL, start, end, NY,
                                     calview.page_deadline())) == 6


def test_skipped_counts_each_kind(monkeypatch):
    start = datetime.combine(date(2026, 11, 1), datetime.min.time(), NY)
    end = datetime.combine(date(2026, 12, 1), datetime.min.time(), NY)
    weekly = ("w.ics", ics(vevent("w", "Weekly", "DTSTART:20261102T120000Z", extra="RRULE:FREQ=WEEKLY")))
    many = ("many.ics", ics(vevent("m", "Many", "DTSTART:20261110T000000Z",
                                   extra=f"RRULE:FREQ=MINUTELY;COUNT={calview.MAX_OCCURRENCES + 1}")))
    nostart = ("n.ics", ics("BEGIN:VEVENT\nUID:n\nDTSTAMP:20260101T000000Z\nSUMMARY:N\nEND:VEVENT"))

    def count(items):
        skipped = calview.Skipped()
        calview.expand_events(items, COLL, start, end, NY, skipped=skipped)
        return skipped.items

    assert count([weekly, GOOD]) == 0
    assert [count([item]) for item in (("bad.ics", "not ical"), many, nostart)] == [1, 1, 1]
    assert count([("bad.ics", "not ical"), many, weekly, nostart]) == 3
    # An item whose occurrences have no start counts once, not once for each.
    monkeypatch.setattr(calview, "event_times", lambda comp, tz: None)
    assert count([weekly]) == 1


def test_skipped_counts_tasks_left_out():
    def todo(uid, props):
        return ics(f"BEGIN:VTODO\nUID:{uid}\nDTSTAMP:20260101T000000Z\nSUMMARY:{uid}\n{props}\nEND:VTODO")

    def count(items):
        skipped = calview.Skipped()
        calview.parse_tasks(items, TZ_TOKYO, NOW, skipped=skipped)
        return skipped.items

    # CANCELLED tasks are left out on purpose. A changed occurrence without
    # its series isn't shown, and isn't counted as unreadable.
    not_counted = [("c.ics", todo("c", "STATUS:CANCELLED")),
                   ("r.ics", todo("r", "RECURRENCE-ID:20261102T090000Z"))]
    assert count(not_counted + [("ok.ics", todo("ok", "DUE;VALUE=DATE:20261205"))]) == 0
    broken = [("bad.ics", "not ical"),
              ("odd.ics", todo("odd", "DUE;VALUE=DURATION:P1D")),
              ("far.ics", todo("far", "DUE:99991231T230000Z"))]
    assert [count([item]) for item in broken] == [1, 1, 1]
    assert count(broken + not_counted) == 3


def test_deadline_is_cleared_after_a_skipped_item(monkeypatch):
    monkeypatch.setattr(calview, "ITEM_SECONDS", -1)
    expand([SPIN])
    # Rule iteration outside expand_events has no deadline...
    assert len(list(rrulestr("FREQ=DAILY;COUNT=10", dtstart=datetime(2026, 1, 1)))) == 10
    # ...and no per-period limit. The first weekly pass (Thursday to Sunday)
    # builds 4 x 2,880 dates; the second, 7 x 2,880.
    big = rrulestr(f"FREQ=WEEKLY;{MINUTES};BYSECOND=0,1;COUNT=12000", dtstart=datetime(2026, 1, 1))
    assert len(list(big)) == 12000
    # Rules built outside expand_events still get between()'s plain list.
    assert isinstance(big.between(datetime(2026, 1, 1), datetime(2026, 1, 2)), list)


def test_day_entries_per_page_are_capped(caplog, monkeypatch):
    # Three 3-day events are 9 entries; with room for 5, the earliest stay.
    items = [(f"{n}.ics", ics(vevent(str(n), f"Trip{n}", f"DTSTART;VALUE=DATE:202611{n}",
                                     f"DTEND;VALUE=DATE:202611{n + 3}")))
             for n in (20, 10, 15)]
    monkeypatch.setattr(calview, "MAX_DAY_ENTRIES", 5)
    events = expand(items)
    skipped = calview.Skipped()
    rows = calview.agenda(events, date(2026, 11, 1), date(2026, 11, 30), skipped)
    assert skipped == calview.Skipped(items=0, truncated=True)
    assert [(d.day, [e.summary for e in es]) for d, es in rows] == [
        (10, ["Trip10"]), (11, ["Trip10"]), (12, ["Trip10"]), (15, ["Trip15"]), (16, ["Trip15"])]
    skipped = calview.Skipped()
    weeks = calview.build_month(2026, 11, 6, events, date(2026, 11, 27), skipped)
    assert sum(len(d.events) for w in weeks for d in w) == 5
    assert skipped.truncated
    assert "page has more than 5 event days" in caplog.text
    # All 9 entries fit exactly: nothing is left out.
    monkeypatch.setattr(calview, "MAX_DAY_ENTRIES", 9)
    skipped = calview.Skipped()
    calview.agenda(events, date(2026, 11, 1), date(2026, 11, 30), skipped)
    calview.build_month(2026, 11, 6, events, date(2026, 11, 27), skipped)
    assert not skipped.truncated


def test_old_and_hourly_rules_still_expand():
    daily = ("d.ics", ics(vevent("d", "Daily", "DTSTART;TZID=America/New_York:19000101T090000",
                                 extra="RRULE:FREQ=DAILY")))
    assert len(expand([daily])) == 60  # Nov 1 – Dec 30; the range ends at Dec 31 00:00
    hourly = ("h.ics", ics(vevent("h", "Hourly", "DTSTART:20261101T000000Z", extra="RRULE:FREQ=HOURLY")))
    # 60 days in New York, one of them 25 hours long (DST ends Nov 1)
    assert len(expand([hourly], first=date(2026, 11, 1), last=date(2026, 12, 31))) == 60 * 24 + 1


def test_list_text_is_shortened_and_shared():
    long_title = "x" * (calview.MAX_LIST_TEXT + 50)
    item = ("l.ics", ics(vevent("l", long_title, "DTSTART:20261102T120000Z", extra="RRULE:FREQ=DAILY;COUNT=3")))
    events = expand([item])
    assert [len(e.summary) for e in events] == [calview.MAX_LIST_TEXT] * 3
    assert events[0].summary is events[1].summary is events[2].summary


def found(items, match):
    return [(e.item, e.start.day, e.summary) for e in expand(items, match=match)]


def test_match_looks_at_title_location_and_description_ignoring_case():
    day = "DTSTART:20261110T120000Z"
    items = [
        ("t.ics", ics(vevent("t", "Caf\u00e9 \u00c9T\u00c9", day))),
        ("l.ics", ics(vevent("l", "Two", day, extra="LOCATION:Haupt Stra\u00dfe 1"))),
        ("d.ics", ics(vevent("d", "Three", day,
                             extra="DESCRIPTION:Bring the Passport\\, please"))),
        ("n.ics", ics(vevent("n", "Four", day))),
    ]
    for match, item in (("\u00e9t\u00e9", "t.ics"), ("CAF\u00c9", "t.ics"),
                        ("STRASSE 1", "l.ics"), ("stra\u00dfe 1", "l.ics"),
                        ("passport, please", "d.ics")):
        assert [f[0] for f in found(items, match)] == [item], match
    assert found(items, "absent") == []
    # One field has to hold the whole text.
    assert found(items, "Two Haupt") == []
    assert len(found(items, None)) == 4


def test_match_reads_the_whole_of_a_long_value():
    text = "x" * calview.MAX_LIST_TEXT + "needle"
    for extra in (f"DESCRIPTION:{text}", f"LOCATION:{text}"):
        item = ("a.ics", ics(vevent("a", "Long", "DTSTART:20261110T120000Z", extra=extra)))
        assert [f[2] for f in found([item], "needle")] == ["Long"], extra[:12]
    item = ("a.ics", ics(vevent("a", text, "DTSTART:20261110T120000Z")))
    assert len(found([item], "needle")) == 1


def test_match_takes_a_changed_occurrence_by_its_own_text():
    item = ("r.ics", ics(
        vevent("r", "Standup", "DTSTART:20261102T120000Z", extra="RRULE:FREQ=WEEKLY;COUNT=3"),
        vevent("r", "Retro", "DTSTART:20261109T120000Z",
               extra="RECURRENCE-ID:20261109T120000Z")))
    assert found([item], "retro") == [("r.ics", 9, "Retro")]
    assert sorted(found([item], "standup")) == [("r.ics", 2, "Standup"), ("r.ics", 16, "Standup")]


def test_match_reads_each_text_of_a_repeated_property():
    item = ("a.ics", ics(vevent("a", "First", "DTSTART:20261110T120000Z",
                                extra="SUMMARY:Second")))
    assert len(found([item], "second")) == 1
    assert found([item], "vtext") == []  # not the list's repr


def test_match_does_not_find_the_placeholder_title():
    item = ("a.ics", ics("BEGIN:VEVENT\nUID:a\nDTSTAMP:20260101T000000Z\n"
                         "DTSTART:20261110T120000Z\nEND:VEVENT"))
    assert [f[2] for f in found([item], None)] == ["(no title)"]
    assert found([item], "title") == []


def test_match_expands_only_the_items_that_can_match(monkeypatch):
    # Expanded, the first would use up time and the second be counted as skipped.
    items = [(f"{uid}.ics", ics(vevent(uid, summary, "DTSTART:20261102T120000Z", extra=rule)))
             for uid, summary, rule in (("s", "Standup", "RRULE:FREQ=DAILY"),
                                        ("b", "Burst", "RRULE:FREQ=MINUTELY"),
                                        ("d", "Dentist", ""))]
    occurrences = calview._occurrences
    expanded = []

    def watched(cal, *args, **kwargs):
        expanded.append(str(cal.walk("VEVENT")[0]["UID"]))
        return occurrences(cal, *args, **kwargs)

    monkeypatch.setattr(calview, "_occurrences", watched)
    skipped = calview.Skipped()
    assert [e.item for e in expand(items, match="dentist", skipped=skipped)] == ["d.ics"]
    assert expanded == ["d"] and skipped.items == 0


def test_match_allows_more_occurrences_of_an_item(caplog, monkeypatch):
    monkeypatch.setattr(calview, "MAX_OCCURRENCES", 2)
    monkeypatch.setattr(calview, "MAX_SEARCH_OCCURRENCES", 4)

    def count(times, match):
        item = ("a.ics", ics(vevent("a", "Pills", "DTSTART:20261102T120000Z",
                                    extra=f"RRULE:FREQ=DAILY;COUNT={times}")))
        skipped = calview.Skipped()
        return len(expand([item], match=match, skipped=skipped)), skipped.items

    assert count(4, "pills") == (4, 0)
    assert count(4, None) == (0, 1)
    assert count(5, "pills") == (0, 1)
    assert "skipping item a.ics: more than 4 occurrences" in caplog.text


def test_match_reads_a_text_shared_by_occurrences_once(monkeypatch):
    # The search runs outside the item's time limit: a long description read
    # for every occurrence would not be stopped.
    reads = []

    class Watched(icalendar.vText):
        def __str__(self):
            reads.append(1)
            return super().__str__()

    parse = calview._parse

    def watched_parse(text):
        cal = parse(text)
        cal.walk("VEVENT")[0]["DESCRIPTION"] = Watched("Bring the passport")
        return cal

    monkeypatch.setattr(calview, "_parse", watched_parse)
    item = ("a.ics", ics(vevent("a", "Trip", "DTSTART:20261102T120000Z",
                                extra="RRULE:FREQ=DAILY;COUNT=20\nDESCRIPTION:x")))
    assert len(expand([item], match="passport")) == 20
    assert len(reads) == 1


SEARCH_TODAY = date(2026, 11, 15)


def hit(item, start, end=None, coll=COLL):
    """An Event as search_results() reads it: all-day for a date, else timed."""
    all_day = not isinstance(start, datetime)
    if end is None:
        end = start + (timedelta(days=1) if all_day else timedelta(hours=1))
    return calview.Event(summary=item, start=start, end=end, all_day=all_day, location="",
                         recurring=False, collection=coll, item=item)


def shown(events, limit=200):
    results, left_out = calview.search_results(events, SEARCH_TODAY, limit)
    return [(e.item, e.start) for e in results], left_out


def test_search_results_show_each_item_once_at_its_next_occurrence_else_its_latest():
    weekly = [hit("weekly", date(2026, 11, d)) for d in (23, 2, 16, 9)]
    ended = [hit("ended", date(2026, 10, d)) for d in (12, 26, 19)]
    later = hit("later", date(2027, 1, 1))
    assert shown([later, *weekly, *ended]) == ([
        ("ended", date(2026, 10, 26)), ("weekly", date(2026, 11, 16)),
        ("later", date(2027, 1, 1))], 0)
    # The same item name in another calendar is another item.
    other = Collection("c2", "/alice/c2/", "Work", "#ff0000", True, False, False)
    assert len(shown([later, hit("later", date(2027, 1, 1), coll=other)])[0]) == 2


def test_search_results_take_an_event_that_still_runs_today_as_next():
    def at(day, hour=0):
        return datetime(2026, 11, day, hour, tzinfo=NY)

    next_week = date(2026, 11, 22)
    for start, end, running in (
            (date(2026, 11, 14), date(2026, 11, 16), True),
            (date(2026, 11, 14), date(2026, 11, 15), False),  # DTEND is the day after
            (at(14, 23), at(15, 1), True),
            (at(14, 23), at(15), False),  # over at midnight
            (at(15), at(15), True),  # no length, today
            (at(14, 9), at(14, 9), False)):
        first = shown([hit("a", start, end), hit("a", next_week)])[0]
        assert first == [("a", start if running else next_week)], (start, end)


def test_search_results_sort_all_day_and_timed_events_by_start():
    events = [hit("c", date(2026, 11, 21)),
              hit("b", datetime(2026, 11, 20, 9, tzinfo=NY)),
              hit("a", date(2026, 11, 20)),
              hit("d", datetime(2026, 11, 20, 8, tzinfo=NY))]
    assert [item for item, _ in shown(events)[0]] == ["a", "d", "b", "c"]


def test_search_results_over_the_limit_keep_the_next_then_the_latest_past():
    events = [hit(f"d{d}", date(2026, 11, d)) for d in (1, 5, 10, 16, 20, 25)]
    assert [item for item, _ in shown(events, 6)[0]] == ["d1", "d5", "d10", "d16", "d20", "d25"]
    assert shown(events, 6)[1] == 0
    results, left_out = shown(events, 4)
    assert [item for item, _ in results] == ["d10", "d16", "d20", "d25"] and left_out == 2
    results, left_out = shown(events, 2)
    assert [item for item, _ in results] == ["d16", "d20"] and left_out == 4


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


def _link_details(item):
    """event_detail for each occurrence the way the pages link it: by the
    occurrence's start and RECURRENCE-ID, as web.event_url() puts them in the
    URL. Returned in the order of the pages' occurrences."""
    return [calview.event_detail(item, NY, e.start.isoformat(), e.rid or None)
            for e in sorted(expand([("r.ics", item)]), key=lambda e: e.sort_key)]


def test_event_detail_shows_occurrence_moved_in_time_and_to_another_day():
    item = ics(
        vevent("r", "Standup", "DTSTART:20261102T140000Z", "DTEND:20261102T143000Z",
               "RRULE:FREQ=WEEKLY;COUNT=4"),
        vevent("r", "Later", "DTSTART:20261109T160000Z", "DTEND:20261109T163000Z",
               "RECURRENCE-ID:20261109T140000Z\nLOCATION:Room 2"),
        vevent("r", "Other day", "DTSTART:20261118T140000Z", "DTEND:20261118T150000Z",
               "RECURRENCE-ID:20261116T140000Z"))
    got = [(d.summary, d.location, d.start, d.end) for d in _link_details(item)]
    assert got == [
        ("Standup", "", datetime(2026, 11, 2, 9, 0, tzinfo=NY), datetime(2026, 11, 2, 9, 30, tzinfo=NY)),
        ("Later", "Room 2", datetime(2026, 11, 9, 11, 0, tzinfo=NY), datetime(2026, 11, 9, 11, 30, tzinfo=NY)),
        ("Other day", "", datetime(2026, 11, 18, 9, 0, tzinfo=NY), datetime(2026, 11, 18, 10, 0, tzinfo=NY)),
        ("Standup", "", datetime(2026, 11, 23, 9, 0, tzinfo=NY), datetime(2026, 11, 23, 9, 30, tzinfo=NY)),
    ]


def test_event_detail_tells_moved_occurrence_from_plain_one_at_the_same_start():
    # "Moved" (RECURRENCE-ID 9 Nov) lands on 16 Nov 09:00, where the plain
    # occurrence is too: both link the same start, only the rid differs.
    item = ics(
        vevent("r", "Standup", "DTSTART:20261102T140000Z", "DTEND:20261102T143000Z",
               "RRULE:FREQ=WEEKLY;COUNT=3"),
        vevent("r", "Moved", "DTSTART:20261116T140000Z", "DTEND:20261116T150000Z",
               "RECURRENCE-ID:20261109T140000Z"))
    on_16th = [e for e in expand([("r.ics", item)]) if e.start.day == 16]
    assert sorted(e.summary for e in on_16th) == ["Moved", "Standup"]
    assert on_16th[0].start == on_16th[1].start and on_16th[0].rid != on_16th[1].rid
    for e in on_16th:
        d = calview.event_detail(item, NY, e.start.isoformat(), e.rid)
        assert (d.summary, d.end - d.start) == (
            e.summary, e.end - e.start)


def test_event_detail_without_rid_prefers_override_that_starts_at_the_clicked_time():
    # A link with no rid is matched by start: "Moved" starts on 16 Nov and its
    # RECURRENCE-ID is 9 Nov; "Gone" has the RECURRENCE-ID 16 Nov but moved away.
    item = ics(
        vevent("r", "Standup", "DTSTART:20261102T140000Z", "DTEND:20261102T143000Z",
               "RRULE:FREQ=WEEKLY;COUNT=3"),
        vevent("r", "Gone", "DTSTART:20261118T140000Z", "DTEND:20261118T143000Z",
               "RECURRENCE-ID:20261116T140000Z"),
        vevent("r", "Moved", "DTSTART:20261116T140000Z", "DTEND:20261116T150000Z",
               "RECURRENCE-ID:20261109T140000Z"))
    assert calview.event_detail(item, NY, "2026-11-16T09:00:00-05:00").summary == "Moved"
    assert calview.event_detail(item, NY, "2026-11-18T09:00:00-05:00").summary == "Gone"
    assert calview.event_detail(item, NY, "2026-11-09T09:00:00-05:00").summary == "Moved"


def test_event_detail_rid_without_override_shows_master_at_clicked_start():
    item = ics(vevent("r", "Standup", "DTSTART:20261102T140000Z", "DTEND:20261102T143000Z",
                      "RRULE:FREQ=WEEKLY"),
               vevent("r", "Moved", "DTSTART:20261116T140000Z", "DTEND:20261116T150000Z",
                      "RECURRENCE-ID:20261109T140000Z"))
    d = calview.event_detail(item, NY, "2026-11-16T09:00:00-05:00", "2026-11-16T09:00:00-05:00")
    assert d.summary == "Standup" and d.start == datetime(2026, 11, 16, 9, 0, tzinfo=NY)
    # A rid that isn't a date is ignored, and the link is read by its start.
    d = calview.event_detail(item, NY, "2026-11-16T09:00:00-05:00", "junk")
    assert d.summary == "Moved"


@pytest.mark.parametrize("range_param", ["THISANDFUTURE", "thisandfuture"])
def test_event_detail_shows_this_and_future_override_on_later_occurrences(range_param):
    # "Changed" moves the 4 Nov occurrence and every later one from 10:00Z to
    # 14:00Z for an hour; "Again", listed first, renames them once more from
    # 6 Nov. Each occurrence's page shows what the month and agenda views show.
    item = ics(
        vevent("r", "Master", "DTSTART:20261102T100000Z", "DTEND:20261102T103000Z",
               "RRULE:FREQ=DAILY;COUNT=7"),
        vevent("r", "Again", "DTSTART:20261106T140000Z", "DTEND:20261106T150000Z",
               f"RECURRENCE-ID;RANGE={range_param}:20261106T100000Z"),
        vevent("r", "Changed", "DTSTART:20261104T140000Z", "DTEND:20261104T150000Z",
               f"RECURRENCE-ID;RANGE={range_param}:20261104T100000Z\nLOCATION:Room 2"))
    shown = sorted(expand([("r.ics", item)]), key=lambda e: e.start)
    got = [(d.summary, d.location, d.start, d.end) for d in _link_details(item)]
    assert got == [(e.summary, e.location, e.start, e.end) for e in shown]
    assert [(s, loc, start.day, start.hour, end - start) for s, loc, start, end in got] == [
        ("Master", "", 2, 5, timedelta(minutes=30)),
        ("Master", "", 3, 5, timedelta(minutes=30)),
        ("Changed", "Room 2", 4, 9, timedelta(hours=1)),
        ("Changed", "Room 2", 5, 9, timedelta(hours=1)),
        ("Again", "", 6, 9, timedelta(hours=1)),
        ("Again", "", 7, 9, timedelta(hours=1)),
        ("Again", "", 8, 9, timedelta(hours=1)),
    ]


@pytest.mark.parametrize("master, override", [
    (("DTSTART:20261102T100000Z", "DTEND:20261102T103000Z"),
     ("DTSTART;VALUE=DATE:20261104", "DTEND;VALUE=DATE:20261105",
      "RECURRENCE-ID;RANGE=THISANDFUTURE:20261104T100000Z")),
    (("DTSTART;VALUE=DATE:20261102", "DTEND;VALUE=DATE:20261103"),
     ("DTSTART:20261104T140000Z", "DTEND:20261104T150000Z",
      "RECURRENCE-ID;VALUE=DATE;RANGE=THISANDFUTURE:20261104")),
    (("DTSTART;VALUE=DATE:20261102", "DTEND;VALUE=DATE:20261103"),
     ("DTSTART:20261104T140000Z", "DTEND:20261106T150000Z",
      "RECURRENCE-ID;VALUE=DATE;RANGE=THISANDFUTURE:20261104")),
])
def test_event_detail_keeps_the_series_kind_after_a_this_and_future_override(master, override):
    # The views show the occurrences after an override that is all-day where
    # the series is timed, or the other way round, in the series' kind, with
    # the override's length (in whole days for an all-day series). Only the
    # four after the override's own occurrence (originally 5 to 8 Nov) are
    # compared; the timed ones moved to the evening before.
    all_day = "DATE" in master[0]
    item = ics(vevent("r", "Master", *master, "RRULE:FREQ=DAILY;COUNT=7"),
               vevent("r", "Changed", *override))
    shown = sorted(expand([("r.ics", item)]), key=lambda e: e.sort_key)
    pairs = [(e, d) for e, d in zip(shown, _link_details(item), strict=True)
             if e.all_day == all_day and e.summary == "Changed"
             and e.rid[:10] > "2026-11-04"]
    assert [e.rid[:10] for e, _ in pairs] == [
        "2026-11-05", "2026-11-06", "2026-11-07", "2026-11-08"]
    for e, d in pairs:
        assert (d.summary, d.all_day, d.start, d.end) == ("Changed", all_day, e.start, e.end)


@pytest.mark.parametrize("rid", [
    "RECURRENCE-ID;RANGE=THISANDFUTURE:P1D",
    "RECURRENCE-ID;RANGE=THISANDFUTURE:-P1D",
    "RECURRENCE-ID;RANGE=THISANDFUTURE;VALUE=TIME:100000",
    "RECURRENCE-ID;RANGE=THISANDFUTURE;VALUE=PERIOD:20261104T100000Z/PT1H",
])
def test_event_detail_ignores_this_and_future_override_whose_id_is_not_a_date(rid):
    item = ics(vevent("r", "Master", "DTSTART;VALUE=DATE:20261102", "DTEND;VALUE=DATE:20261103",
                      "RRULE:FREQ=DAILY;COUNT=7"),
               vevent("r", "Changed", "DTSTART;VALUE=DATE:20261103", "DTEND;VALUE=DATE:20261104",
                      "RECURRENCE-ID;RANGE=THISANDFUTURE;VALUE=DATE:20261103"),
               vevent("r", "Odd", "DTSTART;VALUE=DATE:20261104", extra=rid))
    d = calview.event_detail(item, NY, "2026-11-05", "2026-11-05")
    assert (d.summary, d.start) == ("Changed", date(2026, 11, 5))


def test_event_detail_skips_this_and_future_override_that_cannot_be_shown():
    # 9999-12-31 23:00Z is past year 9999 in Tokyo: that override is passed
    # over and the one before it applies.
    tokyo = ZoneInfo("Asia/Tokyo")
    item = ics(vevent("r", "Master", "DTSTART:20261102T100000Z", "DTEND:20261102T103000Z",
                      "RRULE:FREQ=DAILY"),
               vevent("r", "Changed", "DTSTART:20261104T100000Z", "DTEND:20261104T110000Z",
                      "RECURRENCE-ID;RANGE=THISANDFUTURE:20261104T100000Z"),
               vevent("r", "Far", "DTSTART:20261106T100000Z",
                      extra="RECURRENCE-ID;RANGE=THISANDFUTURE:99991231T230000Z"))
    d = calview.event_detail(item, tokyo, "2026-11-05T19:00:00+09:00", "2026-11-05T19:00:00+09:00")
    assert (d.summary, d.start, d.end - d.start) == (
        "Changed", datetime(2026, 11, 5, 19, 0, tzinfo=tokyo), timedelta(hours=1))


def test_event_detail_falls_back_to_the_override_when_its_end_cannot_be_shown():
    # A link to the last moment of year 9999 with a ten-hour override: its end
    # can't be shown at the linked start, so the override's own times are.
    item = ics(vevent("r", "Master", "DTSTART:20261102T100000Z", "DTEND:20261102T103000Z",
                      "RRULE:FREQ=DAILY"),
               vevent("r", "Long", "DTSTART:20261104T100000Z", "DTEND:20261104T200000Z",
                      "RECURRENCE-ID;RANGE=THISANDFUTURE:20261104T100000Z"))
    at = "9999-12-31T18:00:00-05:00"
    d = calview.event_detail(item, NY, at, at)
    assert (d.summary, d.start, d.end) == (
        "Long", datetime(2026, 11, 4, 5, 0, tzinfo=NY), datetime(2026, 11, 4, 15, 0, tzinfo=NY))


@pytest.mark.parametrize("bad", [
    "DTSTART:20261109T140000Z\nDTSTART:20261109T150000Z",  # given twice
    "DTSTART:20261109T140000Z\nDURATION:garbage",
    "DTSTART;VALUE=PERIOD:20261109T140000Z/20261109T150000Z",
    "DTSTART;VALUE=TIME:140000",
])
def test_event_detail_skips_malformed_changed_occurrence(bad, caplog):
    item = ics(vevent("r", "Standup", "DTSTART:20261102T140000Z", "DTEND:20261102T143000Z",
                      "RRULE:FREQ=WEEKLY"),
               vevent("r", "Broken", bad, None, "RECURRENCE-ID:20261109T140000Z"),
               vevent("r", "Good", "DTSTART:20261116T160000Z", "DTEND:20261116T170000Z",
                      "RECURRENCE-ID:20261116T140000Z"))
    d = calview.event_detail(item, NY, "2026-11-16T11:00:00-05:00", "2026-11-16T09:00:00-05:00")
    assert d.summary == "Good"
    d = calview.event_detail(item, NY, "2026-11-23T09:00:00-05:00")
    assert d.summary == "Standup" and d.start == datetime(2026, 11, 23, 9, 0, tzinfo=NY)
    assert "skipping changed occurrence" in caplog.text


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


def test_only_a_task_directly_in_the_calendar_is_editable():
    task = "BEGIN:VTODO\nUID:t\nDTSTAMP:20260101T000000Z\nSUMMARY:Milk\nEND:VTODO"
    for body, editable in ((task, True), (f"BEGIN:VEVENT\nUID:t\n{task}\nEND:VEVENT", False)):
        [row] = calview.parse_tasks([("t.ics", ics(body))], NY, NOW)
        assert (row.summary, row.editable) == ("Milk", editable)


@pytest.mark.parametrize("tz, extra", [
    ("Asia/Tokyo", "DUE:99991231T230000Z"),
    ("America/New_York", "DUE:00010101T010000Z"),
    ("Asia/Tokyo", "COMPLETED:99991231T230000Z"),
])
def test_task_with_date_out_of_range_is_skipped(tz, extra, caplog):
    tz = ZoneInfo(tz)
    def todo(uid, summary, props):
        return f"BEGIN:VTODO\nUID:{uid}\nDTSTAMP:20260101T000000Z\nSUMMARY:{summary}\n{props}\nEND:VTODO"
    items = [("far.ics", ics(todo("far", "Far", extra))),
             ("ok.ics", ics(todo("ok", "Soon", "DUE;VALUE=DATE:20261205")))]
    tasks = calview.parse_tasks(items, tz, datetime(2026, 11, 27, 12, 0, tzinfo=tz))
    assert [t.summary for t in tasks] == ["Soon"]
    assert "far.ics" in caplog.text and "out of range" in caplog.text


def test_task_due_on_last_representable_day_is_kept():
    tz = ZoneInfo("Asia/Tokyo")
    item = ics("BEGIN:VTODO\nUID:d\nDTSTAMP:20260101T000000Z\nSUMMARY:Last\n"
               "DUE;VALUE=DATE:99991231\nEND:VTODO")
    [t] = calview.parse_tasks([("d.ics", item)], tz, datetime(2026, 11, 27, tzinfo=tz))
    assert t.due == date(9999, 12, 31) and not t.overdue


# Radicale refuses these items on upload and by default skips stored files that
# hold them, so the web app doesn't see them today; parse_tasks takes any text.
@pytest.mark.parametrize("props, reason", [
    ("DUE;VALUE=DURATION:P1D", "DUE is not a date or date-time"),
    ("DUE;VALUE=PERIOD:20260101T000000Z/20260102T000000Z", "DUE is not a date or date-time"),
    ("DUE;VALUE=TIME:120000", "DUE is not a date or date-time"),
    ("DUE:20261201T000000Z\nDUE:20261202T000000Z", "DUE given more than once"),
    ("COMPLETED:20261101T000000Z\nCOMPLETED:20261102T000000Z", "COMPLETED given more than once"),
    ("COMPLETED;VALUE=DURATION:P1D", "COMPLETED is not a date or date-time"),
])
def test_task_with_unusable_due_or_completed_is_skipped(props, reason, caplog):
    def todo(uid, summary, props):
        return f"BEGIN:VTODO\nUID:{uid}\nDTSTAMP:20260101T000000Z\nSUMMARY:{summary}\n{props}\nEND:VTODO"
    items = [("odd.ics", ics(todo("odd", "Odd", props), todo("also", "Also", "PRIORITY:1"))),
             ("ok.ics", ics(todo("ok", "Soon", "DUE;VALUE=DATE:20261205")))]
    tasks = calview.parse_tasks(items, NY, datetime(2026, 11, 27, 12, 0, tzinfo=NY))
    assert [t.summary for t in tasks] == ["Soon", "Also"]
    assert f"skipping task in odd.ics: {reason}" in caplog.text


WEEKLY = ("DTSTART:20261102T090000Z", "DTEND:20261102T100000Z", "RRULE:FREQ=WEEKLY")
ALL_DAY_WEEKLY = ("DTSTART;VALUE=DATE:20261102", "DTEND;VALUE=DATE:20261104",
                  "RRULE:FREQ=WEEKLY")
FIRST = (datetime(2026, 11, 2, 9, 0, tzinfo=timezone.utc),
         datetime(2026, 11, 2, 10, 0, tzinfo=timezone.utc), False)
ALL_DAY_FIRST = (date(2026, 11, 2), date(2026, 11, 4), True)


# Each falls back to the event's own first occurrence.
@pytest.mark.parametrize("zone, occurrence, props, expected", [
    ("Asia/Tokyo", "9999-12-31T23:00:00+00:00", WEEKLY, FIRST),  # past year 9999 locally
    ("UTC", "9999-12-31T23:30:00+00:00", WEEKLY, FIRST),  # its end is past year 9999
    ("America/New_York", "0001-01-01T01:00:00+00:00", WEEKLY, FIRST),  # before year 1 locally
    ("UTC", "9999-12-31", ALL_DAY_WEEKLY, ALL_DAY_FIRST),  # its end is past year 9999
])
def test_event_detail_ignores_occurrence_that_cannot_be_shown(zone, occurrence, props, expected):
    tz = ZoneInfo(zone)
    item = ics(vevent("r", "Standup", *props[:2], props[2]))
    d = calview.event_detail(item, tz, occurrence)
    # Aware datetimes compare by instant, so the UTC expectations hold in any zone.
    assert d.recurring and (d.start, d.end, d.all_day) == expected
    if not d.all_day:
        assert d.start.tzinfo == tz


def test_event_detail_skips_changed_occurrence_that_cannot_be_shown(caplog):
    tz = ZoneInfo("Asia/Tokyo")
    item = ics(vevent("r", "Standup", *WEEKLY[:2], WEEKLY[2]),
               vevent("r", "Moved", "DTSTART:99991231T230000Z", None,
                      "RECURRENCE-ID:99991231T230000Z"))
    d = calview.event_detail(item, tz, "2026-11-23T18:00:00+09:00")
    assert d.summary == "Standup"
    assert (d.start, d.end) == (datetime(2026, 11, 23, 18, 0, tzinfo=tz),
                                datetime(2026, 11, 23, 19, 0, tzinfo=tz))
    assert "changed occurrence, date out of range" in caplog.text


def test_event_detail_skips_changed_occurrence_moved_out_of_range(caplog):
    # Its RECURRENCE-ID matches, but its new DTSTART can't be shown.
    tz = ZoneInfo("Asia/Tokyo")
    item = ics(vevent("r", "Standup", *WEEKLY[:2], WEEKLY[2]),
               vevent("r", "Moved", "DTSTART:99991231T230000Z", None,
                      "RECURRENCE-ID:20261123T090000Z"))
    d = calview.event_detail(item, tz, "2026-11-23T18:00:00+09:00")
    assert d.summary == "Standup"
    assert (d.start, d.end) == (datetime(2026, 11, 23, 18, 0, tzinfo=tz),
                                datetime(2026, 11, 23, 19, 0, tzinfo=tz))
    assert "changed occurrence, date out of range" in caplog.text


def test_event_detail_finds_changed_occurrence_after_one_that_cannot_be_shown(caplog):
    tz = ZoneInfo("Asia/Tokyo")
    item = ics(vevent("r", "Standup", *WEEKLY[:2], WEEKLY[2]),
               vevent("r", "Far", "DTSTART:99991231T230000Z", None,
                      "RECURRENCE-ID:99991231T230000Z"),
               vevent("r", "Moved", "DTSTART:20261123T100000Z", "DTEND:20261123T110000Z",
                      "RECURRENCE-ID:20261123T090000Z"))
    d = calview.event_detail(item, tz, "2026-11-23T18:00:00+09:00")
    assert d.summary == "Moved"
    assert (d.start, d.end) == (datetime(2026, 11, 23, 19, 0, tzinfo=tz),
                                datetime(2026, 11, 23, 20, 0, tzinfo=tz))
    assert "changed occurrence, date out of range" in caplog.text


def test_event_detail_of_event_that_cannot_be_shown_is_none(caplog):
    item = ics(vevent("f", "Far", "DTSTART:99991231T230000Z", "DTEND:99991231T233000Z"))
    assert calview.event_detail(item, ZoneInfo("Asia/Tokyo")) is None
    assert "can't show event, date out of range" in caplog.text


def test_event_detail_of_only_changed_occurrences_is_not_editable():
    item = ics(vevent("o", "Moved", "DTSTART:20261123T100000Z", None,
                      "RECURRENCE-ID:20261123T090000Z"))
    assert calview.event_detail(item, timezone.utc).editable is False
    assert calview.event_to_edit(item, timezone.utc) is None


def test_event_to_edit_reads_the_series_not_a_changed_occurrence():
    # The changed occurrence comes first in the item.
    item = ics(vevent("r", "Moved", "DTSTART:20261130T100000Z", None,
                      "RECURRENCE-ID:20261130T090000Z"),
               vevent("r", "Standup", *WEEKLY[:2], WEEKLY[2]))
    e = calview.event_to_edit(item, timezone.utc)
    assert (e.title, e.start_locked, e.repeats) == ("Standup", True, True)
    assert calview.event_detail(item, timezone.utc).editable is True


@pytest.mark.parametrize("rule, locked", [
    ("RRULE:freq=weekly;count=3;interval=2;wkst=SU", False),
    ("RRULE:FREQ=WEEKLY;BYDAY=MO", True),
    ("RRULE:FREQ=MINUTELY;COUNT=3", True),
    ("EXRULE:FREQ=WEEKLY", True),
])
def test_event_to_edit_locks_the_start_by_the_rule(rule, locked):
    e = calview.event_to_edit(ics(vevent("r", "x", "DTSTART:20261123T090000Z", None, rule)),
                              timezone.utc)
    assert e.start_locked is locked


@pytest.mark.parametrize("start, end, clamped", [
    ("DTSTART:20261123T090000Z", "DTEND:20261123T090000Z", False),
    ("DTSTART:20261123T090000Z", "DTEND;VALUE=DATE:20261123", True),
    ("DTSTART:20261123T090000Z", "DTEND;VALUE=DATE:20261124", False),
    ("DTSTART;VALUE=DATE:20261123", "DTEND:20261123T100000Z", True),
    ("DTSTART;VALUE=DATE:20261123", "DTEND:20261124T100000Z", False),
])
def test_event_to_edit_says_when_the_stored_end_is_too_early_to_show(start, end, clamped):
    e = calview.event_to_edit(ics(vevent("t", "x", start, end)), timezone.utc)
    assert e.end_clamped is clamped


@pytest.mark.parametrize("item", [
    "not a calendar",
    ics(vevent("t", "x", "DTSTART:99991231T230000Z", "DTEND:99991231T233000Z")),
    ics(vevent("t", "x", "DTSTART:20261123T090000Z", None, "DTSTART:20261124T090000Z")),
    ics("BEGIN:VEVENT\r\nUID:n\r\nSUMMARY:x\r\nEND:VEVENT"),
], ids=["unparsable", "out of range", "two starts", "no start"])
def test_event_to_edit_of_an_event_that_cannot_be_read_is_none(item):
    assert calview.event_to_edit(item, ZoneInfo("Asia/Tokyo")) is None


def _messages(caplog):
    return "".join(r.getMessage() for r in caplog.records)


def _assert_escaped(text, *escaped):
    for e in escaped:
        assert e in text
    assert "\n" not in text and "\x1b" not in text and "\x85" not in text


def _todo(extra):
    return ics(f"BEGIN:VTODO\nUID:t\nDTSTAMP:20260101T000000Z\nSUMMARY:T\n{extra}\nEND:VTODO")


TZ_TOKYO = ZoneInfo("Asia/Tokyo")
NOW = datetime(2026, 11, 27, tzinfo=TZ_TOKYO)


def test_deadline_log_escapes_the_item_name(caplog):
    item = ics(vevent("e", "E", "DTSTART:20261127T150000Z"))
    expand_args = (COLL, datetime(2026, 11, 1, tzinfo=NY), datetime(2026, 12, 1, tzinfo=NY), NY)
    calview.expand_events([("b\nFAKE\x1b.ics", item)] * 2, *expand_args, deadline=0.0)
    _assert_escaped(_messages(caplog), "b\\x0aFAKE\\x1b.ics")


def test_too_many_occurrences_log_escapes_the_item_name(caplog):
    many = ics(vevent("m", "M", "DTSTART:20261110T000000Z",
                      extra=f"RRULE:FREQ=MINUTELY;COUNT={calview.MAX_OCCURRENCES + 1}"))
    assert expand([("c\nFAKE\x1b.ics", many)]) == []
    _assert_escaped(_messages(caplog), "c\\x0aFAKE\\x1b.ics: more than")


def test_expansion_failure_log_escapes_the_item_name_and_error(caplog):
    bad = ics(vevent("b", "B", "DTSTART:20261110T000000Z", extra="RRULE:FREQ=DAILY;BYDAY=X\x1bY"))
    assert expand([("c\nFAKE.ics", bad)]) == []
    _assert_escaped(_messages(caplog), "c\\x0aFAKE.ics, recurrence expansion failed", "\\x1b")


def test_changed_occurrence_log_escapes_the_error(caplog):
    item = ics(vevent("r", "R", "DTSTART:20261102T110000Z", extra="RRULE:FREQ=WEEKLY"),
               vevent("r", "R2", "DTSTART:2026\x1b1109T110000Z",
                      extra="RECURRENCE-ID:20261109T110000Z"))
    assert calview.event_detail(item, NY, "2026-11-02T06:00:00-05:00") is not None
    _assert_escaped(_messages(caplog), "can't read it", "\\x1b")


@pytest.mark.parametrize("extra, expected", [
    ("DUE:P1D", "skipping task in t\\x0aFAKE\\x1b.ics: DUE is not a date"),
    ("DUE:20261201T000000Z\nDUE:20261202T000000Z", "skipping task in t\\x0aFAKE\\x1b.ics: DUE given more"),
    ("DUE:99991231T230000Z", "skipping task in t\\x0aFAKE\\x1b.ics, date out of range"),
])
def test_task_log_escapes_the_item_name(extra, expected, caplog):
    assert calview.parse_tasks([("t\nFAKE\x1b.ics", _todo(extra))], TZ_TOKYO, NOW) == []
    _assert_escaped(_messages(caplog), expected)


def test_recurring_task_log_escapes_the_item_name(caplog):
    endless = _todo("RRULE:FREQ=WEEKLY")  # no DTSTART or DUE to repeat from
    [_] = calview.parse_tasks([("t\nFAKE\x1b.ics", endless)], TZ_TOKYO, NOW)
    _assert_escaped(_messages(caplog), "occurrences of the task in t\\x0aFAKE\\x1b.ics: no DTSTART")


def test_log_line_escapes_controls_in_an_unparsable_content_line(caplog):
    assert calview._parse("BEGIN:VCALENDAR\r\nnot a line\x1b[2J\x85\r\nEND:VCALENDAR\r\n") is None
    text = _messages(caplog)
    assert "unparsable calendar item" in text
    _assert_escaped(text, "\\x1b[2J", "\\x85")


def test_log_line_for_a_huge_bad_content_line_is_bounded(caplog):
    bad = "BEGIN:VCALENDAR\r\n" + "x" * 100_000 + "\x1b\r\nEND:VCALENDAR\r\n"
    assert calview._parse(bad) is None
    [record] = caplog.records
    assert len(record.getMessage()) < 400
    assert record.getMessage().endswith("...")


def test_pyproject_limits_dateutil_to_2x():
    # calview._guard_rrule() patches private dateutil internals, so the cap makes
    # allowing a new major version a deliberate change.
    pyproject = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    allowed = Requirement(re.search(r'"(python-dateutil[^"]*)"', pyproject).group(1)).specifier
    assert allowed.contains("2.8.1")
    assert allowed.contains("2.9.0.post0")
    assert not allowed.contains("3.0.0")
    assert not allowed.contains("3.0.1")
    assert not allowed.contains("4.0.0")
    assert not allowed.contains("99")


# -- recurring tasks --------------------------------------------------------------

TASK_NOW = datetime(2026, 11, 27, 12, 0, tzinfo=NY)


def vtodo(*lines):
    return "\n".join(["BEGIN:VTODO", "UID:w", "DTSTAMP:20260101T000000Z", *lines, "END:VTODO"])


def changed(rid, *lines):
    """A changed occurrence of the series: its RECURRENCE-ID, then what it sets."""
    return vtodo(f"RECURRENCE-ID{rid}", *lines)


def recurring(*todos, deadline=None, now=TASK_NOW):
    """The rows and the skipped count for one item holding these VTODOs."""
    skipped = calview.Skipped()
    rows = calview.parse_tasks([("w.ics", ics(*todos))], NY, now, deadline, skipped)
    return rows, skipped.items


# Four Mondays in November 2026; the Tuesday after each is the due day.
FOUR_WEEKS = vtodo("SUMMARY:W", "DTSTART:20261102T090000Z", "DUE:20261103T170000Z",
                   "RRULE:FREQ=WEEKLY;COUNT=4")


def done(day, *lines):
    return changed(f":202611{day:02}T090000Z", "STATUS:COMPLETED", *lines)


def due_utc(month, day, hour=17):
    return datetime(2026, month, day, hour, tzinfo=timezone.utc)


@pytest.mark.parametrize("first", [
    done(2),  # only the status
    done(2, "SUMMARY:W", "DTSTART:20261102T090000Z", "DUE:20261103T170000Z"),  # a full copy
    changed(":20261102T090000Z", "STATUS:CANCELLED"),
])
def test_recurring_task_shows_the_next_open_occurrence(first):
    [t], skipped = recurring(FOUR_WEEKS, first)
    assert (t.summary, t.due, t.completed, t.overdue) == ("W", due_utc(11, 10), False, True)
    assert skipped == 0


def test_recurring_task_skips_every_completed_occurrence():
    [t], _ = recurring(FOUR_WEEKS, done(2), done(9))
    assert (t.due, t.completed) == (due_utc(11, 17), False)


def test_recurring_task_with_every_occurrence_completed_is_completed():
    [t], skipped = recurring(FOUR_WEEKS, *[
        changed(f":202611{day:02}T090000Z", f"COMPLETED:202611{day:02}T100000Z")
        for day in (2, 9, 16, 23)])
    assert (t.summary, t.due, t.completed, t.overdue) == ("W", due_utc(11, 24), True, False)
    assert t.completed_at == due_utc(11, 23, 10) and skipped == 0


def test_recurring_task_with_every_occurrence_cancelled_is_left_out():
    cancelled = [changed(f":202611{day:02}T090000Z", "STATUS:CANCELLED")
                 for day in (2, 9, 16, 23)]
    assert recurring(FOUR_WEEKS, *cancelled) == ([], 0)


def test_completed_master_completes_the_series():
    [t], _ = recurring(vtodo("SUMMARY:W", "STATUS:COMPLETED", "DTSTART:20261102T090000Z",
                             "DUE:20261103T170000Z", "RRULE:FREQ=WEEKLY;COUNT=4"))
    assert (t.due, t.completed) == (due_utc(11, 3), True)


@pytest.mark.parametrize("dates, rid, due", [
    (("DTSTART;VALUE=DATE:20261102", "DUE;VALUE=DATE:20261102"),
     ";VALUE=DATE:20261102", date(2026, 11, 9)),
    (("DUE:20261102T170000Z",), ":20261102T170000Z", due_utc(11, 9)),  # no DTSTART
])
def test_recurring_task_all_day_or_with_due_only(dates, rid, due):
    [t], skipped = recurring(vtodo(*dates, "RRULE:FREQ=WEEKLY;COUNT=4"),
                             changed(rid, "STATUS:COMPLETED"))
    assert (t.due, t.completed, skipped) == (due, False, 0)
    assert isinstance(t.due, datetime) == isinstance(due, datetime)


def test_recurring_task_without_due_gets_none():
    [t], skipped = recurring(vtodo("DTSTART:20261102T090000Z", "RRULE:FREQ=WEEKLY"))
    assert (t.due, t.completed, skipped) == (None, False, 0)


def test_recurring_task_whose_master_dates_were_moved_forward():
    [t], _ = recurring(vtodo("DTSTART:20261130T090000Z", "DUE:20261201T170000Z",
                             "RRULE:FREQ=WEEKLY"))
    assert (t.due, t.overdue) == (due_utc(12, 1), False)


def test_old_daily_task_shows_its_first_open_occurrence():
    [t], skipped = recurring(vtodo("DTSTART;VALUE=DATE:20100101", "DUE;VALUE=DATE:20100101",
                                   "RRULE:FREQ=DAILY"))
    assert (t.due, skipped) == (date(2010, 1, 1), 0)


def test_recurring_task_with_many_completed_occurrences():
    start = date(2025, 11, 1)
    completed = [changed(f";VALUE=DATE:{start + timedelta(days=n):%Y%m%d}", "STATUS:COMPLETED")
                 for n in range(390)]
    [t], skipped = recurring(vtodo("DTSTART;VALUE=DATE:20251101", "DUE;VALUE=DATE:20251101",
                                   "RRULE:FREQ=DAILY"), *completed)
    assert (t.due, t.completed, skipped) == (start + timedelta(days=390), False, 0)


# Daily since 2025: without stopping after the change, the search for an open
# occurrence would go over MAX_OCCURRENCES.
DAILY_2025 = vtodo("SUMMARY:W", "DESCRIPTION:d", "PRIORITY:2", "DTSTART;VALUE=DATE:20250101",
                   "DUE;VALUE=DATE:20250101", "RRULE:FREQ=DAILY")


def test_recurring_task_completed_from_one_occurrence_on():
    [t], skipped = recurring(
        DAILY_2025, changed(";RANGE=THISANDFUTURE;VALUE=DATE:20250101", "STATUS:COMPLETED"))
    assert (t.summary, t.description, t.priority) == ("W", "d", 2)
    assert (t.completed, skipped) == (True, 0)


def test_recurring_task_cancelled_from_one_occurrence_on():
    assert recurring(DAILY_2025, changed(";RANGE=THISANDFUTURE;VALUE=DATE:20250101",
                                         "STATUS:CANCELLED")) == ([], 0)


def test_recurring_task_changed_from_one_occurrence_on():
    [t], _ = recurring(FOUR_WEEKS, done(2), changed(
        ";RANGE=THISANDFUTURE:20261109T090000Z", "SUMMARY:T", "DTSTART:20261110T090000Z",
        "DUE:20261112T170000Z"))
    assert (t.summary, t.due, t.completed) == ("T", due_utc(11, 12), False)


@pytest.mark.parametrize("start, due, expected", [
    ("20261001T090000Z", "20261002T170000Z", due_utc(10, 2)),  # to before the series
    ("20400101T090000Z", "20400102T170000Z",  # to past the searched years
     datetime(2040, 1, 2, 17, tzinfo=timezone.utc)),
])
def test_recurring_task_finds_a_moved_occurrence(start, due, expected):
    [t], skipped = recurring(
        vtodo("DTSTART:20261102T090000Z", "DUE:20261103T170000Z", "RRULE:FREQ=WEEKLY;COUNT=2"),
        done(2), changed(":20261109T090000Z", f"DTSTART:{start}", f"DUE:{due}"))
    assert (t.due, t.completed, skipped) == (expected, False, 0)


# The next occurrence is in 2035 or 2040, past the searched years: the series
# isn't completed, so its own data is shown and the row counted.
@pytest.mark.parametrize("repeat", [
    "RRULE:FREQ=YEARLY;INTERVAL=10",
    "RRULE:FREQ=YEARLY;INTERVAL=10;COUNT=3",
    "RRULE:FREQ=YEARLY;INTERVAL=10;UNTIL=20500101",
    "RDATE;VALUE=DATE:20400101",
    "RDATE;VALUE=PERIOD:20400101T000000Z/20400102T000000Z",
])
def test_recurring_task_open_only_past_the_searched_years(repeat, caplog):
    [t], skipped = recurring(
        vtodo("DTSTART;VALUE=DATE:20250101", "DUE;VALUE=DATE:20250102", repeat),
        changed(";VALUE=DATE:20250101", "STATUS:COMPLETED"))
    assert (t.due, t.completed, skipped) == (date(2025, 1, 2), False, 1)
    assert "no open occurrence in the searched years" in caplog.text


@pytest.mark.parametrize("repeat", [
    "RRULE:FREQ=WEEKLY;UNTIL=20261109T090000Z",
    "RDATE:20261109T090000Z",
])
def test_recurring_task_that_has_ended_is_completed(repeat):
    [t], skipped = recurring(vtodo("DTSTART:20261102T090000Z", repeat), done(2), done(9))
    assert (t.completed, skipped) == (True, 0)


@pytest.mark.parametrize("dates, repeat, reason", [
    (("DTSTART:20261102T090000Z", "DUE:20261103T170000Z"), "RRULE:FREQ=MINUTELY",
     f"more than {calview.MAX_OCCURRENCES} occurrences"),
    (("DTSTART:20261102T090000Z", "DUE:20261103T170000Z"),
     "RRULE:FREQ=DAILY;BYHOUR=" + ",".join(map(str, range(24)))
     + ";BYMINUTE=" + ",".join(map(str, range(60)))
     + ";BYSECOND=" + ",".join(map(str, range(60))), "recurrence rules have too many times of day"),
    ((), "RRULE:FREQ=WEEKLY", "no DTSTART or DUE to repeat from"),
])
def test_recurring_task_that_cannot_be_expanded_is_kept(dates, repeat, reason, caplog):
    [t], skipped = recurring(vtodo("SUMMARY:W", *dates, repeat), done(2))
    assert (t.summary, t.completed, skipped) == ("W", False, 1)
    assert t.due == (due_utc(11, 3) if dates else None)
    assert f"can't work out the occurrences of the task in w.ics: {reason}" in caplog.text


def complete_shown(*todos):
    """The item after completing the occurrence its row shows."""
    item = ics(*todos)
    occurrence = calview.task_occurrence("w.ics", item, NY, TASK_NOW, calview.page_deadline())
    return edits.complete_task(item, TASK_NOW, occurrence)


def added_dates(stored):
    """The date lines of the last VTODO, the one that completing added."""
    last = stored.split("BEGIN:VTODO\r\n")[-1].split("\r\n")
    return [line for line in last if re.split("[;:]", line)[0] in ("RECURRENCE-ID", "DTSTART", "DUE")]


DUBLIN = ";TZID=Europe/Dublin:"


@pytest.mark.parametrize("todos, expected", [
    pytest.param(
        [vtodo("DTSTART:20261102T090000", "DUE:20261103T170000", "RRULE:FREQ=WEEKLY")],
        ["RECURRENCE-ID:20261102T090000", "DTSTART:20261102T090000", "DUE:20261103T170000"],
        id="floating"),
    pytest.param(
        [vtodo(f"DTSTART{DUBLIN}20261102T090000", "DUE;TZID=Europe/Paris:20261103T170000",
               "RRULE:FREQ=WEEKLY")],
        [f"RECURRENCE-ID{DUBLIN}20261102T090000", f"DTSTART{DUBLIN}20261102T090000",
         "DUE;TZID=Europe/Paris:20261103T170000"],
        id="DUE in its own zone"),
    # An added date in another zone is written in the series' zone.
    pytest.param(
        [vtodo(f"DTSTART{DUBLIN}20261102T090000", "RDATE;TZID=America/New_York:20261109T040000"),
         changed(f"{DUBLIN}20261102T090000", "STATUS:COMPLETED")],
        [f"RECURRENCE-ID{DUBLIN}20261109T090000", f"DTSTART{DUBLIN}20261109T090000"],
        id="RDATE in another zone"),
    # The app's own marker, sent by a client, doesn't pick the VTODO to change.
    pytest.param(
        [vtodo("DUE:20261102T090000Z", "RRULE:FREQ=WEEKLY", "X-ROWV-SOURCE:0")],
        ["RECURRENCE-ID:20261102T090000Z", "DUE:20261102T090000Z"],
        id="marker in the item"),
])
def test_completed_occurrence_is_written_as_the_series_is(todos, expected):
    stored = complete_shown(*todos)
    assert stored.count("BEGIN:VTODO") == len(todos) + 1
    assert sorted(added_dates(stored)) == sorted(expected)
    # The row has moved on from the occurrence.
    [before], _ = recurring(*todos)
    [after] = calview.parse_tasks([("w.ics", stored)], NY, TASK_NOW)
    assert (after.completed, after.rid) != (before.completed, before.rid)


@pytest.mark.parametrize("repeat", [
    "RDATE:20261109T100000Z",
    "RRULE:FREQ=DAILY;BYHOUR=9,17",
    "RRULE:FREQ=DAILY;BYHOUR=9",
    "RRULE:FREQ=DAILY;BYMINUTE=30",
    "RRULE:FREQ=DAILY;BYSECOND=30",
    "RRULE:FREQ=WEEKLY;BYHOUR=8,20",
    "RRULE:FREQ=HOURLY;INTERVAL=12",
    "RRULE:FREQ=MINUTELY;INTERVAL=720",
    "RRULE:FREQ=SECONDLY;INTERVAL=43200",
])
def test_series_of_dates_with_times_is_not_editable(repeat):
    # Expansion gives such a time as its date, which no changed occurrence replaces.
    item = vtodo("DTSTART;VALUE=DATE:20261102", repeat)
    # with the next occurrence still to be added, or changed by the item already
    for todos in ([item], [item, changed(";VALUE=DATE:20261102", "STATUS:NEEDS-ACTION")]):
        [t], skipped = recurring(*todos)
        assert (t.completed, t.editable, skipped) == (False, False, 0)
        with pytest.raises(edits.NotEditable):
            complete_shown(*todos)


@pytest.mark.parametrize("todos", [
    pytest.param([FOUR_WEEKS, FOUR_WEEKS.replace("UID:w", "UID:b")], id="two series"),
    pytest.param([FOUR_WEEKS, FOUR_WEEKS.replace("SUMMARY:W", "SUMMARY:V")],
                 id="two series of one UID"),
    pytest.param([FOUR_WEEKS, done(2).replace("UID:w", "UID:b")],
                 id="a changed occurrence of another task"),
])
def test_item_holding_more_than_one_task_is_not_editable(todos):
    # Radicale refuses to store such an item.
    rows, skipped = recurring(*todos)
    assert rows and skipped == 0
    assert [(t.editable, t.rid) for t in rows] == [(False, "")] * len(rows)
    with pytest.raises(edits.NotEditable):
        complete_shown(*todos)


@pytest.mark.parametrize("first, moved, rid", [
    # The earliest open occurrence: March and April are moved before February.
    pytest.param("RRULE:FREQ=MONTHLY",
                 [(";VALUE=DATE:20261102", "20261102", "STATUS:COMPLETED"),
                  (";VALUE=DATE:20270102", "20261120", "STATUS:NEEDS-ACTION"),
                  (";VALUE=DATE:20261202", "20261120", "STATUS:NEEDS-ACTION")],
                 "2026-12-02", id="open"),
    # The latest completed one, in a series that has ended.
    pytest.param("RRULE:FREQ=MONTHLY;COUNT=3",
                 [(";VALUE=DATE:20261102", "20270320", "STATUS:COMPLETED"),
                  (";VALUE=DATE:20261202", "20270320", "STATUS:COMPLETED"),
                  (";VALUE=DATE:20270102", "20270102", "STATUS:COMPLETED")],
                 "2026-12-02", id="completed"),
])
def test_occurrences_moved_to_one_time_are_chosen_the_same_way(monkeypatch, first, moved, rid):
    todos = [vtodo("DUE;VALUE=DATE:20261102", first),
             *(changed(original, f"DUE;VALUE=DATE:{due}", status)
               for original, due, status in moved)]
    occurrences = calview._occurrences
    # the library's order for moved occurrences differs from one parse to the next
    for order in (list, lambda found: list(reversed(found))):
        monkeypatch.setattr(calview, "_occurrences",
                            lambda *args, order=order: order(occurrences(*args)))
        [t], skipped = recurring(*todos)
        assert (t.rid, skipped) == (rid, 0)


def test_recurrence_id_given_twice_in_a_completed_series_gives_no_button():
    rid = "RECURRENCE-ID:20261109T090000Z"
    [t], skipped = recurring(
        vtodo("DTSTART:20261102T090000Z", "RRULE:FREQ=WEEKLY", "STATUS:COMPLETED"),
        vtodo(rid, rid))
    assert (t.completed, t.editable, skipped) == (True, False, 0)


def completed_series(count):
    """A completed repeating task holding ``count`` more of them."""
    lines = ("DTSTART:20261102T090000Z", "RRULE:FREQ=WEEKLY", "STATUS:COMPLETED")
    inner = "\n".join([vtodo(*lines)] * count)
    return vtodo(*lines, inner)


def test_item_of_many_completed_series_is_looked_over_once(monkeypatch):
    walks = []
    walk = icalendar.Calendar.walk

    def counted(self, *args, **kwargs):
        walks.append(1)
        return walk(self, *args, **kwargs)

    monkeypatch.setattr(icalendar.Calendar, "walk", counted)
    counts = []
    for count in (2, 20):
        walks.clear()
        rows, skipped = recurring(completed_series(count))
        assert (len(rows), skipped) == (count + 1, 0)
        assert not any(t.editable for t in rows)
        counts.append(len(walks))
    assert counts[0] == counts[1]  # not once more for each row


def test_passed_page_deadline_gives_a_completed_series_no_button():
    item = vtodo("DTSTART:20261102T090000Z", "RRULE:FREQ=WEEKLY", "STATUS:COMPLETED")
    [t], skipped = recurring(item, deadline=time.monotonic() - 1)
    assert (t.completed, t.editable, skipped) == (True, False, 1)
    with pytest.raises(edits.NotEditable):
        calview.task_occurrence("w.ics", ics(item), NY, TASK_NOW, time.monotonic() - 1)


def test_recurring_task_with_times_the_series_cannot_hold_is_not_editable():
    # The added date is in UTC, so every occurrence gets a zone the series lacks.
    item = vtodo("DTSTART:20261102T090000", "RDATE:20261109T090000Z")
    [t], skipped = recurring(item)
    assert (t.editable, t.rid, skipped) == (False, "", 0)
    with pytest.raises(edits.NotEditable):
        complete_shown(item)


# recurring_ical_events would show a DUE other than the one written, so the
# series' own is shown and the row counted.
@pytest.mark.parametrize("dates, due", [
    (("DTSTART:20261130T090000Z", "DUE;VALUE=DATE:20261201"), date(2026, 12, 1)),
    (("DTSTART;VALUE=DATE:20261201", "DUE:20261202T170000Z"), due_utc(12, 2)),
    (("DTSTART:20261130T090000Z", "DUE:20261201T020000"), datetime(2026, 12, 1, 2, tzinfo=NY)),
    (("DTSTART;VALUE=DATE:20261202", "DUE;VALUE=DATE:20261201"), date(2026, 12, 1)),
    (("DTSTART:20261202T090000Z", "DUE:20261201T170000Z"), due_utc(12, 1)),
])
def test_recurring_task_with_dates_that_do_not_fit_is_kept(dates, due, caplog):
    [t], skipped = recurring(vtodo(*dates, "RRULE:FREQ=WEEKLY"))
    assert (t.due, t.completed, skipped) == (due, False, 1)
    assert isinstance(t.due, datetime) == isinstance(due, datetime)
    assert "DUE is before DTSTART or a different kind of value" in caplog.text


def test_recurring_task_with_a_changed_occurrence_due_before_its_start_is_kept():
    [t], skipped = recurring(FOUR_WEEKS, done(2), changed(
        ":20261109T090000Z", "DTSTART:20261110T090000Z", "DUE:20261105T170000Z"))
    assert (t.due, t.completed, skipped) == (due_utc(11, 3), False, 1)


def test_recurring_task_changed_occurrence_with_only_a_duration():
    third = changed(":20261116T090000Z", "SUMMARY:third", "DURATION:P1D")
    [t], skipped = recurring(FOUR_WEEKS, third)
    assert (t.summary, t.due, skipped) == ("W", due_utc(11, 3), 0)
    # once it is the next open one, it has no DUE, like any task with a DURATION
    [t], skipped = recurring(FOUR_WEEKS, done(2), done(9), third)
    assert (t.summary, t.due, skipped) == ("third", None, 0)


def test_yearly_task_on_29_february_shows_the_next_one():
    [t], skipped = recurring(
        vtodo("DTSTART;VALUE=DATE:20240229", "DUE;VALUE=DATE:20240229", "RRULE:FREQ=YEARLY"),
        changed(";VALUE=DATE:20240229", "STATUS:COMPLETED"),
        now=datetime(2024, 3, 1, tzinfo=NY))  # almost four years before it
    assert (t.due, t.completed, skipped) == (date(2028, 2, 29), False, 0)


def test_recurring_task_started_long_ago_is_searched_past_now():
    # removed by EXDATE: no changed occurrence's date reaches past the old ones
    removed = ",".join(f"{year}0301" for year in range(2010, 2027))
    [t], skipped = recurring(vtodo("DTSTART;VALUE=DATE:20100301", "DUE;VALUE=DATE:20100301",
                                   "RRULE:FREQ=YEARLY", f"EXDATE;VALUE=DATE:{removed}"))
    assert (t.due, t.completed, skipped) == (date(2027, 3, 1), False, 0)


def test_recurring_task_starting_years_from_now():
    [t], skipped = recurring(vtodo("DTSTART;VALUE=DATE:20400101", "DUE;VALUE=DATE:20400101",
                                   "RRULE:FREQ=WEEKLY"))
    assert (t.due, t.completed, skipped) == (date(2040, 1, 1), False, 0)


def test_two_recurring_tasks_in_one_item_keep_to_their_own_occurrences():
    # "b" is completed from its first occurrence on, long before "w" starts
    other = [vtodo(*lines).replace("UID:w", "UID:b") for lines in (
        ("SUMMARY:B", "DTSTART:20261001T090000Z", "DUE:20261001T170000Z", "RRULE:FREQ=DAILY"),
        ("RECURRENCE-ID;RANGE=THISANDFUTURE:20261001T090000Z", "STATUS:COMPLETED"))]
    rows, skipped = recurring(FOUR_WEEKS, done(2), *other)
    assert {t.summary: (t.completed, t.due.month) for t in rows} == {
        "W": (False, 11), "B": (True, 10)}
    assert next(t.due for t in rows if t.summary == "W") == due_utc(11, 10)
    assert skipped == 0


# An open occurrence moved to after the change that completes the rest.
@pytest.mark.parametrize("name", ["DTSTART", "DUE"])
def test_recurring_task_moved_past_the_change_that_completes_it(name):
    [t], skipped = recurring(
        vtodo("SUMMARY:W", f"{name}:20261102T170000Z", "RRULE:FREQ=DAILY"),
        changed(":20261102T170000Z", "SUMMARY:moved", f"{name}:20261201T170000Z"),
        changed(";RANGE=THISANDFUTURE:20261103T170000Z", "STATUS:COMPLETED"))
    assert (t.summary, t.completed, skipped) == ("moved", False, 0)


def test_recurring_task_with_due_only_keeps_it_on_a_changed_occurrence():
    [t], skipped = recurring(vtodo("DUE:20261102T170000Z", "RRULE:FREQ=WEEKLY;COUNT=2"),
                             changed(":20261102T170000Z", "SUMMARY:first"))
    assert (t.summary, t.due, skipped) == ("first", due_utc(11, 2), 0)


def test_many_changed_occurrences_stop_at_the_time_limit(monkeypatch, caplog):
    # each time converted takes a second of a fake clock, as if it were in a
    # slow VTIMEZONE of the item's own
    clock = [0.0]
    original = calview._local

    def slow_local(value, tz):
        clock[0] += 1
        return original(value, tz)

    monkeypatch.setattr(calview, "monotonic", lambda: clock[0])
    monkeypatch.setattr(calview, "_local", slow_local)
    monkeypatch.setattr(calview, "ITEM_SECONDS", 10)
    completed = [changed(f":{datetime(2026, 1, 1, 9) + timedelta(days=n):%Y%m%dT%H%M%S}Z",
                         "STATUS:COMPLETED") for n in range(200)]
    [t], skipped = recurring(vtodo("SUMMARY:W", "DTSTART:20260101T090000Z",
                                   "DUE:20260101T170000Z", "RRULE:FREQ=DAILY"), *completed)
    assert (t.summary, t.due, skipped) == (
        "W", datetime(2026, 1, 1, 17, tzinfo=timezone.utc), 1)
    assert "recurrence took too long to expand" in caplog.text
    assert clock[0] < 20  # not one conversion for each changed occurrence


def test_passed_page_deadline_keeps_tasks_as_their_series_has_them():
    plain = "BEGIN:VTODO\nUID:p\nDTSTAMP:20260101T000000Z\nSUMMARY:P\nEND:VTODO"
    rows, skipped = recurring(FOUR_WEEKS, done(2), plain, deadline=time.monotonic() - 1)
    assert [(t.summary, t.due) for t in rows] == [("W", due_utc(11, 3)), ("P", None)]
    assert skipped == 1


def crlf(*lines):
    return "".join(line + "\r\n" for line in lines)


ALARM = crlf("BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:Reminder", "TRIGGER:-PT15M",
             "END:VALARM")
EDIT_SUMMARY = crlf('SUMMARY;LANGUAGE=de;X-FOO="a:b;c":Plan\\, budget\\; and a \u00fcbe',
                    " r-long title \U0001F600 that a client has folded",
                    "\twith a tab as well")
EDIT_DESCRIPTION = crlf("DESCRIPTION:first\\nsecond")
EDIT_CATEGORIES = crlf("CATEGORIES:A,B\\,C")
# What an edit must leave alone, and the lines the tests below replace.
EDIT_ITEM = (
    crlf("BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:test",
         "BEGIN:VTIMEZONE", "TZID:Europe/Dublin", "BEGIN:STANDARD",
         "DTSTART:19701025T020000", "TZOFFSETFROM:+0100", "TZOFFSETTO:+0000",
         "END:STANDARD", "END:VTIMEZONE",
         "BEGIN:VEVENT", "UID:m", "DTSTAMP:20260101T000000Z")
    + EDIT_SUMMARY + EDIT_DESCRIPTION
    + crlf("LOCATION:Room 1", "DTSTART;TZID=Europe/Dublin:20260301T100000",
           "RRULE:FREQ=WEEKLY;COUNT=4",
           'ATTENDEE;CN="Bob, B.";PARTSTAT=ACCEPTED:mailto:bob@example.com')
    + EDIT_CATEGORIES
    + crlf("CATEGORIES:D", "X-CUSTOM;X-P=1:val\\,ue;with:stuff",
           "X-LONE-CR;P=a\rEND:v")  # Radicale serves this as one line
    + ALARM
    + crlf("X-AFTER-ALARM:1", "END:VEVENT",
           "BEGIN:VEVENT", "UID:m", "RECURRENCE-ID;TZID=Europe/Dublin:20260308T100000",
           "SUMMARY:moved", "DTSTART;TZID=Europe/Dublin:20260309T100000", "END:VEVENT",
           "END:VCALENDAR"))


def parse_master(text=EDIT_ITEM):
    root = icaledit.parse(text)
    master = next(p for p in root.parts
                  if isinstance(p, icaledit.Component) and p.name == "VEVENT")
    return root, master


def replaced(text, *changes):
    for old, new in changes:
        assert text.count(old) == 1
        text = text.replace(old, new)
    return text


def test_icaledit_round_trip_is_byte_identical():
    assert icaledit.write(icaledit.parse(EDIT_ITEM)) == EDIT_ITEM


def test_parse_reads_any_line_endings_and_name_case():
    item = icaledit.parse("begin:vcalendar\n"
                          "Beg\n in:vevent \n"
                          "uid:a\n"
                          "\n"
                          "sum\n mary:old\n"
                          "x-keep:fol\n\tded\n"
                          "end:vevent\n"
                          "end:vcalendar \n")
    [event] = item.parts
    icaledit.set_props(event, {"UID": ["UID:b"], "SUMMARY": ["SUMMARY:new"]})
    assert icaledit.write(item) == crlf(
        "BEGIN:VCALENDAR", "BEGIN:VEVENT", "UID:b", "SUMMARY:new", "x-keep:fol", "\tded",
        "END:VEVENT", "END:VCALENDAR")


def test_set_props_changes_only_named_lines():
    root, master = parse_master()
    assert icaledit.get_lines(master, "CATEGORIES") == ["CATEGORIES:A,B\\,C", "CATEGORIES:D"]
    # folded in the item, and read unfolded
    [summary] = icaledit.get_lines(master, "SUMMARY")
    assert summary.endswith("a \u00fcber-long title \U0001F600 that a client has folded"
                            "with a tab as well")
    icaledit.set_props(master, {"SUMMARY": ["SUMMARY:New"], "LOCATION": [],
                                "CATEGORIES": ["CATEGORIES:E"]})
    assert icaledit.write(root) == replaced(
        EDIT_ITEM, (EDIT_SUMMARY, "SUMMARY:New\r\n"), ("LOCATION:Room 1\r\n", ""),
        (EDIT_CATEGORIES, "CATEGORIES:E\r\n"), ("CATEGORIES:D\r\n", ""))


def test_set_props_leaves_alarm_description_alone():
    root, master = parse_master()
    icaledit.set_props(master, {"DESCRIPTION": ["DESCRIPTION:New"]})
    assert icaledit.write(root) == replaced(EDIT_ITEM, (EDIT_DESCRIPTION, "DESCRIPTION:New\r\n"))
    icaledit.set_props(master, {"DESCRIPTION": []})
    assert icaledit.write(root) == replaced(EDIT_ITEM, (EDIT_DESCRIPTION, ""))


def test_set_props_inserts_before_subcomponents():
    root, master = parse_master()
    icaledit.set_props(master, {"STATUS": ["STATUS:TENTATIVE"], "URL": ["URL:http://example.com"]})
    assert icaledit.write(root) == replaced(
        EDIT_ITEM, (ALARM, crlf("STATUS:TENTATIVE", "URL:http://example.com") + ALARM))
    # with no subcomponent, at the end
    plain = icaledit.parse(crlf("BEGIN:VTODO", "UID:t", "END:VTODO"))
    icaledit.set_props(plain, {"STATUS": ["STATUS:COMPLETED"]})
    assert icaledit.write(plain) == crlf("BEGIN:VTODO", "UID:t", "STATUS:COMPLETED", "END:VTODO")


@pytest.mark.parametrize("line, octets", [
    ("X:" + "a" * 73, [75]),
    ("X:" + "a" * 74, [75, 2]),
    ("X:" + "\U0001F600" * 40, [74, 73, 17]),  # four octets each
    ("X:" + "\u20ac" * 50, [74, 73, 7]),       # three octets each
], ids=["75", "76", "four-octets", "three-octets"])
def test_fold_keeps_75_octets_and_whole_characters(line, octets):
    folded = icaledit.fold(line)
    assert [len(piece.encode()) for piece in folded.split("\r\n")] == octets
    assert icaledit.unfold(folded) == line


def test_set_props_folds_new_lines():
    item = icaledit.parse(crlf("BEGIN:VEVENT", "UID:a", "END:VEVENT"))
    icaledit.set_props(item, {"SUMMARY": ["SUMMARY:" + "a" * 80]})
    assert icaledit.write(item) == crlf("BEGIN:VEVENT", "UID:a", "SUMMARY:" + "a" * 67,
                                        " " + "a" * 13, "END:VEVENT")


@pytest.mark.parametrize("break_", ["\r\n", "\r", "\n"])
def test_set_props_refuses_a_line_with_a_line_break(break_):
    root, master = parse_master()
    with pytest.raises(ValueError):
        icaledit.set_props(master, {"LOCATION": [],
                                    "URL": [f"URL:a{break_}ATTENDEE:mailto:bob@example.com"]})
    assert icaledit.write(root) == EDIT_ITEM


@pytest.mark.parametrize("value, escaped", [
    ("a\r\nEND:VEVENT", "a\\nEND:VEVENT"),
    ("a\rEND:VEVENT", "a\\nEND:VEVENT"),
    ("a\nATTENDEE:x", "a\\nATTENDEE:x"),
])
def test_text_line_cannot_inject_lines(value, escaped):
    item = icaledit.parse(crlf("BEGIN:VEVENT", "UID:a", "END:VEVENT"))
    icaledit.set_props(item, {"SUMMARY": [icaledit.text_line("SUMMARY", value)]})
    assert icaledit.write(item) == crlf("BEGIN:VEVENT", "UID:a", "SUMMARY:" + escaped,
                                        "END:VEVENT")


def test_text_line_escapes_text_that_radicale_reads_back_as_typed():
    typed = "C:\\New, a;b\\n\nnext"
    line = icaledit.text_line("SUMMARY", typed, ["LANGUAGE=de"])
    assert line == "SUMMARY;LANGUAGE=de:C:\\\\New\\, a\\;b\\\\n\\nnext"
    item = vobject.readOne(crlf("BEGIN:VCALENDAR", "BEGIN:VEVENT", line, "END:VEVENT",
                                "END:VCALENDAR"))
    assert item.vevent.summary.value == typed


EVIL = "ATTENDEE:mailto:evil@example.com"


@pytest.mark.parametrize("typed, stored", [
    # whitespace that fills a folded line
    ("a" * 67 + "\u00a0" * 37 + EVIL, "a" * 67 + " " + EVIL),
    # the same, split by control characters that Radicale removes
    ("a" * 67 + "\u3000" * 19 + "\x01" + "\u3000" * 5 + "\x01" + EVIL, "a" * 67 + " " + EVIL),
    ("quoted-printable =", "quoted\u2010printable ="),
    ("Quoted-\x01Printable =", "Quoted\u2010Printable ="),
    # "=" as the 75th octet of the line, at its end and inside it
    ("quoted-printable " + "a" * 49 + "=", "quoted\u2010printable " + "a" * 49 + "="),
    ("quoted-printable " + "a" * 49 + "=b", "quoted\u2010printable " + "a" * 49 + "=b"),
], ids=["whitespace", "controls", "qp", "qp-controls", "qp-75th", "qp-fold"])
def test_text_line_is_only_text_to_radicale(typed, stored):
    item = icaledit.parse(crlf(
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:test", "BEGIN:VEVENT", "UID:a",
        "DTSTAMP:20260101T000000Z", "DTSTART:20260101T000000Z", "SUMMARY:x",
        "ATTENDEE:mailto:bob@example.com", "END:VEVENT", "END:VCALENDAR"))
    [event] = [p for p in item.parts if isinstance(p, icaledit.Component)]
    icaledit.set_props(event, {"SUMMARY": [icaledit.text_line("SUMMARY", typed)]})
    text = icaledit.write(item)
    for _ in range(2):  # as uploaded, then as Radicale folds it again
        [read] = read_components(text)
        assert read.vevent.summary.value == stored
        assert [a.value for a in read.vevent.attendee_list] == ["mailto:bob@example.com"]
        text = read.serialize()


def test_split_line_keeps_quoted_parameters_whole():
    assert icaledit.split_line('organizer;CN="Alice; A:B";X=1:mailto:alice@example.com') == (
        "ORGANIZER", ['CN="Alice; A:B"', "X=1"], "mailto:alice@example.com")
    with pytest.raises(ValueError):
        icaledit.split_line('X;P="a:b"')


DUBLIN_SUMMER = datetime(2026, 7, 1, 9, 30, 0, 123456, tzinfo=ZoneInfo("Europe/Dublin"))


@pytest.mark.parametrize("args, line", [
    ((date(2026, 3, 1),), "DTSTART;VALUE=DATE:20260301"),
    ((datetime(2026, 3, 1, 9, 30),), "DTSTART:20260301T093000"),
    ((datetime(2026, 3, 1, 9, 30, tzinfo=timezone.utc),), "DTSTART:20260301T093000Z"),
    ((DUBLIN_SUMMER,), "DTSTART:20260701T083000Z"),
    ((DUBLIN_SUMMER, "Europe/Dublin"), "DTSTART;TZID=Europe/Dublin:20260701T093000"),
    ((DUBLIN_SUMMER, "a:b"), 'DTSTART;TZID="a:b":20260701T093000'),
    ((DUBLIN_SUMMER, "Berlin, Bern"), 'DTSTART;TZID="Berlin, Bern":20260701T093000'),
    ((DUBLIN_SUMMER, "a;b"), 'DTSTART;TZID="a;b":20260701T093000'),
    ((DUBLIN_SUMMER, None, ["X-P=1"]), "DTSTART;X-P=1:20260701T083000Z"),
])
def test_time_line(args, line):
    assert icaledit.time_line("DTSTART", *args) == line


@pytest.mark.parametrize("text", [
    "",
    crlf("UID:a"),
    crlf("BEGIN:VCALENDAR", "BEGIN:VEVENT", "END:VEVENT"),
    crlf("BEGIN:VCALENDAR", "BEGIN:VEVENT", "END:VCALENDAR", "END:VEVENT"),
    crlf("END:VCALENDAR"),
    crlf("BEGIN:VCALENDAR", "END:VCALENDAR", "BEGIN:VCALENDAR", "END:VCALENDAR"),
    crlf("BEGIN:VCALENDAR", "END:VCALENDAR", "UID:a"),
    crlf(" folded", "BEGIN:VCALENDAR", "END:VCALENDAR"),  # continues no line
])
def test_parse_rejects_unbalanced(text):
    with pytest.raises(ValueError):
        icaledit.parse(text)


@pytest.mark.parametrize("before, after", [
    (["SEQUENCE:3"], 4),
    ([], 1),
    (["SEQUENCE:x"], 1),
    (["SEQUENCE:-7"], 1),
])
def test_touch_raises_sequence(before, after):
    item = icaledit.parse(crlf("BEGIN:VEVENT", "UID:a", "DTSTAMP:20260101T000000Z", *before,
                               "END:VEVENT"))
    icaledit.touch(item, DUBLIN_SUMMER)
    stamp = "20260701T083000Z"
    # an existing SEQUENCE keeps its place; missing lines are added at the end
    added = [f"SEQUENCE:{after}", f"LAST-MODIFIED:{stamp}"]
    if not before:
        added.reverse()
    assert icaledit.write(item) == crlf("BEGIN:VEVENT", "UID:a", f"DTSTAMP:{stamp}", *added,
                                        "END:VEVENT")
