"""HA software integration test. No switch services are registered or called."""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from rdms_fixture_support import source_operations

import custom_components.shift_plus.coordinator as coordinator_module
from custom_components.shift_plus.coordinator import ShiftPlusCoordinator
from custom_components.shift_plus.rdms_runner import RdmsRunner
from custom_components.shift_plus.roster.engine import RosterEngine
from custom_components.shift_plus.storage import ShiftPlusStore
from custom_components.shift_plus.sync import SyncState

FIX = Path(__file__).parent / "fixtures" / "rdms_app_snapshot.json"


@pytest.mark.asyncio
async def test_app_snapshots_persist_and_replace_tasks_in_ha(tmp_path, monkeypatch):
    now = datetime.fromisoformat("2026-12-16T05:00:00+00:00")
    monkeypatch.setattr(
        coordinator_module.dt_util, "now", lambda tz=None: now.astimezone(tz)
    )
    hass = HomeAssistant(str(tmp_path))
    hass.config.time_zone = "Europe/Dublin"
    # Fail immediately if any service is attempted.
    forbidden = AsyncMock(side_effect=AssertionError("No outputs in test mode"))
    monkeypatch.setattr(type(hass.services), "async_call", forbidden)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    store = ShiftPlusStore(hass, "test")
    await store.async_load()
    phone = SyncState({"replica_id": "phone"})
    store.last_successful_sync = now.isoformat()
    entry = SimpleNamespace(
        entry_id="test",
        data={},
        options={},
        pref_disable_polling=True,
        async_on_unload=lambda cb: None,
    )
    coordinator = ShiftPlusCoordinator(hass, entry, store, RosterEngine())
    runner = RdmsRunner(hass, "test")
    coordinator.rdms_runner = runner

    previous = set()
    for suffix in ("", ".edited", ".cancelled"):
        snapshot = json.loads(Path(str(FIX) + suffix).read_text())
        operations = source_operations(phone, snapshot)
        record = phone.local_change("rdms_schedule", "active", snapshot)
        await store.async_merge([*operations, record], "phone", 0)
        coordinator.data = await coordinator._async_update_data()
        if not previous:
            await runner.async_start(coordinator)
        else:
            await runner.async_reconcile()
        current = set(runner.ledger.tasks)
        expected = {e["id"]: e for r in snapshot["days"] for e in r["events"]}
        assert all(
            all(e[field] == value for field, value in expected[key].items())
            for key, e in runner.ledger.tasks.items()
            if key in expected
        )
        assert set(expected).issubset(runner.ledger.tasks)
        if suffix == ".edited":
            assert previous - current
        if suffix == ".cancelled":
            assert not any(
                e["duty_date"] == "2026-12-16" for e in runner.ledger.tasks.values()
            )
        previous = current
    runner.stop()
    # Read both the replicated snapshot and task ledger from a fresh HA instance.
    second = HomeAssistant(str(tmp_path))
    second_store = ShiftPlusStore(second, "test")
    await second_store.async_load()
    assert second_store.records("rdms_schedule")[0]["days"] == snapshot["days"]
    second_coordinator = ShiftPlusCoordinator(
        second, entry, second_store, RosterEngine()
    )
    second_coordinator.data = await second_coordinator._async_update_data()
    second_runner = RdmsRunner(second, "test")
    await second_runner.async_start(second_coordinator)
    assert set(second_runner.ledger.tasks) == previous
    second_runner.stop()
    forbidden.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_ha_timer_simulation_never_calls_outputs(tmp_path, monkeypatch):
    import asyncio
    from datetime import UTC, timedelta

    hass = HomeAssistant(str(tmp_path))
    forbidden = AsyncMock(side_effect=AssertionError("No physical services allowed"))
    monkeypatch.setattr(type(hass.services), "async_call", forbidden)
    when = datetime.now(UTC) + timedelta(seconds=0.15)
    event = {
        "id": "timer",
        "kind": "on",
        "duty_date": when.date().isoformat(),
        "scheduled_at": when.isoformat(),
        "execute_until": (when + timedelta(minutes=1)).isoformat(),
    }
    coordinator = SimpleNamespace(
        data={"upcoming_rdms_bookings": [event]},
        async_add_listener=lambda cb: lambda: None,
        time_zone=UTC,
    )
    coordinator.last_update_success = True
    coordinator.booking_schedule_for_execution = lambda at: [event]
    coordinator.async_update_listeners = lambda: None
    runner = RdmsRunner(hass, "timer", simulate=True)
    await runner.async_start(coordinator)
    try:
        for _ in range(40):
            if runner.ledger.history.get("timer", {}).get("status") == "simulated":
                break
            await asyncio.sleep(0.05)
        async with runner.lock:
            assert runner.ledger.history["timer"]["status"] == "simulated"
    finally:
        runner.stop()
    forbidden.assert_not_awaited()
    restarted = RdmsRunner(HomeAssistant(str(tmp_path)), "timer", simulate=True)
    await restarted.async_start(coordinator)
    assert restarted.ledger.history["timer"]["status"] == "simulated"
    assert not restarted.ledger.tasks
    restarted.stop()


def test_dispatch_revalidation_includes_due_event(monkeypatch):
    from datetime import UTC, timedelta

    now = datetime.now(UTC)
    event = {"id": "due", "scheduled_at": (now - timedelta(seconds=1)).isoformat()}
    coordinator = object.__new__(ShiftPlusCoordinator)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    # Use the same time filter as the received schedule.
    monkeypatch.setattr(
        ShiftPlusCoordinator,
        "booking_schedule_for_display",
        lambda self, at: (
            [],
            [event] if datetime.fromisoformat(event["scheduled_at"]) > at else [],
            [],
        ),
    )
    assert coordinator.is_current_booking(event)
