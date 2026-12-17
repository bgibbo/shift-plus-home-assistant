"""Contract tests using snapshots emitted by the Flutter app."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from custom_components.shift_plus.roster.booking_ledger import BookingLedger
from custom_components.shift_plus.roster.received_schedule import received_schedule
from custom_components.shift_plus.sync import SyncState

FIX = Path(__file__).parent / "fixtures" / "rdms_app_snapshot.json"
NOW = datetime(2026, 12, 16, 5, tzinfo=UTC)


def load(suffix=""):
    return json.loads(Path(str(FIX) + suffix).read_text())


def receive(payload, now=NOW):
    return received_schedule(payload, roster_id="non-core-2", unit_id="unit-b", now=now)


def test_dart_times_are_preserved_exactly():
    snapshot = load()
    rows, tasks = receive(snapshot)
    assert len(rows) == 28
    original = {e["id"]: e for r in snapshot["days"] for e in r["events"]}
    assert all(e == original[e["id"]] for e in tasks)
    assert all(
        r["events"]
        == next(x for x in snapshot["days"] if x["date"] == r["date"])["events"]
        for r in rows
    )
    assert next(r for r in rows if r["date"] == "2026-12-18")["amended"]
    assert len(next(r for r in rows if r["date"] == "2026-12-19")["events"]) == 1


def test_sync_edits_cancel_replace_tasks_and_survive_restart():
    phone = SyncState({"replica_id": "phone"})
    ha = SyncState({"replica_id": "ha"})
    ledger = BookingLedger()
    for suffix in ("", ".edited", ".cancelled"):
        record = phone.local_change("rdms_schedule", "active", load(suffix))
        ha.merge(record)
        ha = SyncState(ha.to_dict())
        _, tasks = receive(ha.records["rdms_schedule:active"].payload)
        ledger.reconcile(tasks, NOW)
        ledger = BookingLedger(ledger.snapshot())
        day = [e for e in ledger.tasks.values() if e["duty_date"] == "2026-12-16"]
        assert len(day) == (0 if suffix == ".cancelled" else 2)
        if suffix == ".edited":
            edited_off = next(e for e in day if e["kind"] == "off")
        if suffix == "":
            original_off = next(e for e in day if e["kind"] == "off")
        if suffix == ".edited":
            assert edited_off["id"] != original_off["id"]
            assert original_off["id"] not in ledger.tasks


def test_midnight_and_stale_or_invalid_snapshot():
    snapshot = load()
    row = next(r for r in snapshot["days"] if r["date"] == "2026-12-18")
    row["events"][1]["scheduled_at"] = "2026-12-19T00:05:00Z"
    _, tasks = receive(snapshot, datetime(2026, 12, 19, 0, 3, tzinfo=UTC))
    assert any(e["duty_date"] == "2026-12-18" and e["kind"] == "off" for e in tasks)
    _, tasks = receive(snapshot, datetime(2026, 12, 19, 0, 6, tzinfo=UTC))
    assert not any(e["id"] == row["events"][1]["id"] for e in tasks)
    snapshot["unit_id"] = "wrong"
    with pytest.raises(ValueError):
        receive(snapshot)


def test_changed_source_invalidates_old_schedule():
    from custom_components.shift_plus.roster.received_schedule import source_matches

    snapshot = load()
    source = snapshot["source"]
    args = {
        "overtime": source["overtime"],
        "leave": source["annual_leave"],
        "roster_settings": source["roster_schedule_settings"],
    }
    assert source_matches(snapshot, **args)
    assert not source_matches(snapshot, **{**args, "overtime": []})
    assert not source_matches(snapshot, **{**args, "leave": []})
    assert not source_matches(snapshot, **{**args, "roster_settings": {}})
