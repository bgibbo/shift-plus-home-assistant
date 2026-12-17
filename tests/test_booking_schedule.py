from datetime import date, datetime
from zoneinfo import ZoneInfo

from custom_components.shift_plus.roster.booking_schedule import booking_events
from custom_components.shift_plus.roster.engine import Duty

ZONE = ZoneInfo("Europe/Dublin")


def duty(category, label):
    return Duty(
        date(2026, 12, 16),
        "core",
        "unit-a",
        9,
        70,
        category,
        category,
        label,
        None,
        False,
        False,
        None,
    )


def times(d, overtime=None, leave=None):
    events = booking_events(d, overtime=overtime, leave=leave, time_zone=ZONE)
    return {e["kind"]: datetime.fromisoformat(e["scheduled_at"]) for e in events}


def test_early_and_late_windows_stable():
    early = duty("early", "07:00-17:00")
    t = times(early)
    assert (t["on"].hour, 31) <= (t["on"].hour, t["on"].minute) <= (6, 44)
    assert (17, 1) <= (t["off"].hour, t["off"].minute) <= (17, 14)
    assert times(early) == t
    t = times(duty("late", "14:00-00:00"))
    assert (13, 31) <= (t["on"].hour, t["on"].minute) <= (13, 44)
    assert t["off"].date() == date(2026, 12, 17)
    assert (0, 1) <= (t["off"].hour, t["off"].minute) <= (0, 14)


def test_overtime_continuity_and_rest():
    rest = duty("rest", None)
    assert times(rest) == {}
    ot = {"start_minutes": 480, "finish_minutes": 1020}
    t = times(rest, ot)
    assert (7, 46) <= (t["on"].hour, t["on"].minute) <= (7, 59)
    assert (17, 1) <= (t["off"].hour, t["off"].minute) <= (17, 14)
    t = times(duty("late", "14:00-00:00"), {**ot, "finish_minutes": 840})
    assert (7, 46) <= (t["on"].hour, t["on"].minute) <= (7, 59)
    assert t["off"].date() == date(2026, 12, 17)
    t = times(
        duty("early", "07:00-17:00"), {"start_minutes": 1020, "finish_minutes": 1260}
    )
    assert (21, 1) <= (t["off"].hour, t["off"].minute) <= (21, 14)


def test_leave_uses_existing_boundary_rules():
    d = duty("early", "07:00-17:00")
    assert times(d, leave={"day_portion": "fullDay"}) == {}
    assert set(times(d, leave={"day_portion": "morning"})) == {"off"}
    assert set(times(d, leave={"day_portion": "afternoon"})) == {"on"}


def test_separate_rest_overtime_periods_are_identified():
    from datetime import date
    from zoneinfo import ZoneInfo

    from custom_components.shift_plus.roster.booking_schedule import (
        rest_overtime_events,
    )
    from custom_components.shift_plus.roster.engine import Duty

    duty = Duty(
        date(2030, 1, 1),
        "core",
        "unit-a",
        1,
        28,
        "R",
        "rest",
        None,
        None,
        False,
        False,
        None,
    )
    records = [
        {"id": "a", "start_minutes": 480, "finish_minutes": 510},
        {"id": "b", "start_minutes": 600, "finish_minutes": 630},
        {"id": "c", "start_minutes": 620, "finish_minutes": 660},
    ]
    events = rest_overtime_events(
        duty, records, leave=None, time_zone=ZoneInfo("Europe/Dublin")
    )
    assert len(events) == 4
    assert {tuple(e["overtime_ids"]) for e in events} == {("a",), ("b", "c")}
    assert len({e["booking_key"] for e in events}) == 4
