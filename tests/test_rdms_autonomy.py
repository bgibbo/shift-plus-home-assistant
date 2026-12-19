"""Virtual-time production schedule tests. No HA services or physical outputs."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from custom_components.shift_plus.coordinator import ShiftPlusCoordinator
from custom_components.shift_plus.rdms_config import live_ready
from custom_components.shift_plus.roster.booking_ledger import BookingLedger
from custom_components.shift_plus.roster.engine import RosterEngine

ZONE = ZoneInfo("Europe/Dublin")


def coordinator(records):
    obj = object.__new__(ShiftPlusCoordinator)
    obj.entry = SimpleNamespace(data={}, options={})
    obj.store = SimpleNamespace(
        records=lambda kind: records.get(kind, []),
        last_successful_sync="2026-12-19T04:46:00+00:00",
        sync=SimpleNamespace(conflicts={"unresolved": True}),
    )
    obj.engine = RosterEngine()
    obj.time_zone = ZONE
    return obj


def test_six_months_without_sync_with_rollover_restarts_and_dst():
    records = {
        "active_configuration": [
            {
                "active_roster_id": "non-core-2",
                "active_unit_id": "unit-b",
                "include_tour_briefing": True,
            }
        ]
    }
    coord = coordinator(records)
    options = {"rdms_on_switch": "switch.output6", "rdms_off_switch": "switch.output5"}
    start = datetime(2026, 12, 19, 0, tzinfo=ZONE)
    ledger = BookingLedger()
    executed = set()
    for day in range(185):
        now = start + timedelta(days=day)
        assert live_ready(options, coord, now)
        events = coord.booking_schedule_for_execution(now)
        assert any(
            e["duty_date"] >= (now.date() + timedelta(days=50)).isoformat()
            for e in events
        )
        if day % 11 == 0:
            ledger = BookingLedger(ledger.snapshot())
            ledger.recover()
        ledger.reconcile(events, now)
        for event in events:
            when = datetime.fromisoformat(event["scheduled_at"])
            if when.astimezone(ZONE).date() != now.date():
                continue
            # Delayed callbacks and restarts inside the booking window.
            at = min(
                when + timedelta(seconds=20),
                datetime.fromisoformat(event["execute_until"]),
            )
            ledger.reconcile(events, at)
            claimed = ledger.claim(event["id"], at, startup=day % 11 == 0)
            if claimed:
                assert event["id"] not in executed
                executed.add(event["id"])
                ledger.finish(event["id"], "simulated", at)
            assert ledger.claim(event["id"], at) is None
    assert len(executed) > 200


def test_rest_overtime_leave_amendments_and_independent_off():
    start = datetime(2026, 12, 19, 0, tzinfo=ZONE)
    engine = RosterEngine()
    rest = next(
        start + timedelta(days=i)
        for i in range(30)
        if not engine.duty(
            (start + timedelta(days=i)).date(), "non-core-2", "unit-b"
        ).working
    )
    work = next(
        start + timedelta(days=i)
        for i in range(30)
        if engine.duty(
            (start + timedelta(days=i)).date(), "non-core-2", "unit-b"
        ).working
    )
    records = {
        "active_configuration": [
            {"active_roster_id": "non-core-2", "active_unit_id": "unit-b"}
        ],
        "overtime": [
            {
                "id": "ot1",
                "date": rest.date().isoformat(),
                "start_minutes": 600,
                "finish_minutes": 660,
            }
        ],
        "annual_leave": [
            {
                "id": "leave",
                "start_date": work.date().isoformat(),
                "number_of_days": 1,
                "day_portion": "fullDay",
            }
        ],
    }
    coord = coordinator(records)

    def events_for(day):
        return [
            e
            for e in coord.booking_schedule_for_execution(start)
            if e["duty_date"] == day.date().isoformat()
        ]

    assert not events_for(work)
    original = events_for(rest)
    assert {e["kind"] for e in original} == {"on", "off"}
    records["overtime"][0]["finish_minutes"] = 720
    edited = events_for(rest)
    assert {e["id"] for e in original} != {e["id"] for e in edited}
    ledger = BookingLedger()
    ledger.reconcile(original, start)
    ledger.reconcile(edited, start)
    assert set(ledger.tasks) == {e["id"] for e in edited}
    off = next(e for e in edited if e["kind"] == "off")
    due = datetime.fromisoformat(off["scheduled_at"])
    assert ledger.claim(off["id"], due)  # No matching book-on needed.
    ledger.finish(off["id"], "simulated", due)
    records["overtime"].clear()
    ledger.reconcile(events_for(rest), start)
    assert not ledger.tasks


def test_restore_skipped_future_off_without_replaying_missed_on():
    now = datetime(2026, 12, 19, 10, 30, tzinfo=UTC)
    on = {
        "id": "on",
        "kind": "on",
        "duty_date": "2026-12-19",
        "scheduled_at": "2026-12-19T06:42:00+00:00",
        "execute_until": "2026-12-19T06:59:00+00:00",
    }
    off = {
        "id": "off",
        "kind": "off",
        "duty_date": "2026-12-19",
        "scheduled_at": "2026-12-19T17:05:00+00:00",
        "execute_until": "2026-12-19T17:14:00+00:00",
    }
    ledger = BookingLedger(
        {
            "history": {
                "on": {**on, "status": "missed"},
                "off": {
                    **off,
                    "status": "skipped",
                    "reason": "No confirmed matching book-on",
                },
            }
        }
    )
    ledger.reconcile([on, off], now)
    assert set(ledger.tasks) == {"off"}
    assert ledger.history["on"]["status"] == "missed"
    assert ledger.snapshot()["prior_attempts"][0]["status"] == "skipped"
    assert ledger.claim("off", datetime.fromisoformat(off["scheduled_at"]))
    ledger.finish("off", "relay_activated", datetime.fromisoformat(off["scheduled_at"]))
    ledger.reconcile([on, off], datetime.fromisoformat(off["scheduled_at"]))
    assert not ledger.tasks


def test_last_scheduled_minute_allows_normal_callback_latency():
    coord = coordinator(
        {
            "active_configuration": [
                {
                    "active_roster_id": "non-core-2",
                    "active_unit_id": "unit-b",
                }
            ]
        }
    )
    now = datetime(2026, 12, 19, tzinfo=ZONE)
    events = coord.booking_schedule_for_execution(now)
    for event in events:
        scheduled = datetime.fromisoformat(event["scheduled_at"])
        deadline = datetime.fromisoformat(event["execute_until"])
        assert deadline >= scheduled + timedelta(seconds=1)
        assert BookingLedger.in_window(event, scheduled + timedelta(seconds=1))
        assert not BookingLedger.in_window(event, deadline + timedelta(microseconds=1))
