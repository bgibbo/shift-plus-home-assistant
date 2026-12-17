"""Exercise replicated overtime edits with a disconnected replica and reconnect."""

from datetime import date
from zoneinfo import ZoneInfo

from custom_components.shift_plus.roster.booking_schedule import booking_events
from custom_components.shift_plus.roster.engine import Duty
from custom_components.shift_plus.sync import SyncState


def test_overtime_add_edit_cancel_rebuilds_schedule_after_sync():
    phone = SyncState({"replica_id": "phone"})
    ha = SyncState({"replica_id": "ha"})
    duty = Duty(
        date(2026, 12, 16),
        "non-core-2",
        "unit-b",
        9,
        28,
        "R",
        "rest",
        None,
        None,
        False,
        False,
        None,
    )

    def events():
        record = ha.records.get("overtime:ot")
        ot = record.payload if record and not record.tombstone else None
        return booking_events(
            duty, overtime=ot, leave=None, time_zone=ZoneInfo("Europe/Dublin")
        )

    added = phone.local_change(
        "overtime",
        "ot",
        {"date": "2026-12-16", "start_minutes": 480, "finish_minutes": 1020},
    )
    ha.merge(added)
    first = events()
    assert len(first) == 2

    # While disconnected, HA retains its last received snapshot.
    edited = phone.local_change(
        "overtime",
        "ot",
        {"date": "2026-12-16", "start_minutes": 480, "finish_minutes": 1260},
    )
    assert events() == first
    ha.merge(edited)
    assert events()[1]["id"] != first[1]["id"]
    cancelled = phone.local_change("overtime", "ot", None, tombstone=True)
    ha.merge(cancelled)
    assert events() == []
    ha.merge(added)
    assert events() == []
