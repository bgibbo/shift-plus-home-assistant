"""No test contacts physical switches."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.shift_plus import rdms_runner as mod
from custom_components.shift_plus.rdms_config import (
    live_ready,
    mode_for,
    relay_settings,
    roster_digest,
)


def setup_runner(monkeypatch, mode="Simulation"):
    disk = SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()
    )
    monkeypatch.setattr(mod, "Store", lambda *args: disk)
    hass = SimpleNamespace(services=SimpleNamespace(async_call=AsyncMock()))
    runner = mod.RdmsRunner(hass, "test", options={"rdms_mode": mode})
    return runner, hass, disk


@pytest.mark.asyncio
async def test_disabled_persists_without_timer(monkeypatch):
    runner, hass, disk = setup_runner(monkeypatch, "Disabled")
    now = datetime.now(UTC)
    event = {
        "id": "a",
        "duty_date": now.date().isoformat(),
        "kind": "on",
        "scheduled_at": (now + timedelta(hours=1)).isoformat(),
    }
    runner.coordinator = SimpleNamespace(data={"upcoming_rdms_bookings": [event]})
    await runner.async_reconcile()
    assert "a" in runner.ledger.tasks and not runner.timers
    hass.services.async_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_simulation_claims_once_without_outputs(monkeypatch):
    runner, hass, _ = setup_runner(monkeypatch)
    now = datetime.now(UTC)
    event = {
        "id": "a",
        "duty_date": now.date().isoformat(),
        "kind": "on",
        "scheduled_at": (now - timedelta(seconds=1)).isoformat(),
    }
    runner.coordinator = SimpleNamespace(last_update_success=True)
    monkeypatch.setattr(mod, "booking_is_current", lambda *args: True)
    runner.ledger.tasks["a"] = event
    await runner._callback("a")(now)
    await runner._callback("a")(now)
    assert runner.ledger.history["a"]["status"] == "simulated"
    hass.services.async_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_pulse_releases_even_on_failure(monkeypatch):
    state = SimpleNamespace(state="off")
    hass = SimpleNamespace(
        states=SimpleNamespace(get=lambda _: state),
        services=SimpleNamespace(
            async_call=AsyncMock(side_effect=[RuntimeError(), None])
        ),
    )
    with pytest.raises(RuntimeError):
        await mod.async_book_pulse(hass, "switch.test", 2, {})
    assert [call.args[1] for call in hass.services.async_call.await_args_list] == [
        "turn_on",
        "turn_off",
    ]


def test_live_requires_explicit_verified_configuration():
    now = datetime.now(UTC)
    store = SimpleNamespace(
        last_successful_sync=now.isoformat(),
        sync=SimpleNamespace(conflicts={}),
        records=lambda _: [{}],
    )
    coord = SimpleNamespace(
        store=store, time_zone=UTC, config={"roster_id": "test", "unit_id": "test"}
    )
    opts = {
        "rdms_on_switch": "switch.test_on",
        "rdms_off_switch": "switch.test_off",
        "rdms_live_authorized": True,
        "rdms_verified_until": now.date().isoformat(),
    }
    assert mode_for({}) == "Disabled"
    assert mode_for({"rdms_simulation": True}) == "Simulation"
    assert not relay_settings({**opts, "rdms_off_switch": "switch.test_on"})
    assert not live_ready(opts, coord, now)
    opts["rdms_verified_digest"] = roster_digest(coord)
    assert live_ready(opts, coord, now)
    coord.config["roster_id"] = "changed"
    assert not live_ready(opts, coord, now)


@pytest.mark.asyncio
async def test_disable_cancels_timers_without_erasing_schedule(monkeypatch):
    runner, _, _ = setup_runner(monkeypatch)
    cancelled = []
    runner.ledger.tasks["a"] = {"id": "a"}
    runner.timers["a"] = ({}, lambda: cancelled.append(True))
    await runner.async_disable()
    assert runner.mode == "Disabled" and cancelled == [True]
    assert "a" in runner.ledger.tasks


@pytest.mark.asyncio
async def test_arm_requires_disconnection_and_disabled_mode(monkeypatch):
    runner, _, _ = setup_runner(monkeypatch, "Disabled")
    with pytest.raises(ValueError):
        await runner.async_arm_rest_test(False)
    runner.mode = "Simulation"
    with pytest.raises(ValueError):
        await runner.async_arm_rest_test(True)


@pytest.mark.asyncio
async def test_mode_change_rejects_live_without_authorization(monkeypatch):
    from custom_components.shift_plus.rdms_control import async_change_mode

    runner, hass, _ = setup_runner(monkeypatch, "Disabled")
    entry = SimpleNamespace(
        options={},
        runtime_data=SimpleNamespace(coordinator=SimpleNamespace(), rdms_runner=runner),
    )
    with pytest.raises(ValueError):
        await async_change_mode(hass, entry, "Live")
    assert runner.mode == "Disabled"


@pytest.mark.parametrize(
    "age,expected", [(0, True), (47, True), (49, False), (-1, False)]
)
def test_sync_freshness(age, expected):
    from custom_components.shift_plus.rdms_config import sync_fresh

    now = datetime.now(UTC)
    store = SimpleNamespace(
        last_successful_sync=(now - timedelta(hours=age)).isoformat(),
        sync=SimpleNamespace(conflicts={}),
        records=lambda _: [{}],
    )
    assert sync_fresh(store, now) is expected


def test_relay_configuration_is_portable():
    assert relay_settings({}) is None
    opts = {"rdms_on_switch": "switch.alpha", "rdms_off_switch": "switch.beta"}
    assert relay_settings(opts) == ({"on": "switch.alpha", "off": "switch.beta"}, 2)
    assert relay_settings({**opts, "rdms_pulse_seconds": 0}) is None
    assert relay_settings({**opts, "rdms_pulse_seconds": 11}) is None


@pytest.mark.asyncio
async def test_arm_rejects_rest_without_overtime(monkeypatch):
    runner, _, _ = setup_runner(monkeypatch, "Disabled")
    runner.options = {
        "rdms_on_switch": "switch.alpha",
        "rdms_off_switch": "switch.beta",
    }
    now = datetime.now(UTC)
    store = SimpleNamespace(
        last_successful_sync=now.isoformat(),
        sync=SimpleNamespace(conflicts={}),
        records=lambda _: [{}],
    )
    runner.coordinator = SimpleNamespace(
        store=store,
        last_update_success=True,
        time_zone=UTC,
        data={
            "rdms_booking_days": [
                {"date": now.date().isoformat(), "code": "R", "overtime": None}
            ]
        },
    )
    with pytest.raises(ValueError, match="No overtime"):
        await runner.async_arm_rest_test(True)


@pytest.mark.asyncio
async def test_live_callback_requires_verified_current_schedule(monkeypatch):
    runner, hass, _ = setup_runner(monkeypatch, "Live")
    runner.coordinator = SimpleNamespace(
        last_update_success=True, async_update_listeners=lambda: None
    )
    now = datetime.now(UTC)
    runner.ledger.tasks["a"] = {
        "id": "a",
        "kind": "on",
        "duty_date": now.date().isoformat(),
        "scheduled_at": (now - timedelta(seconds=1)).isoformat(),
    }
    monkeypatch.setattr(mod, "execution_ready", lambda *args: False)
    await runner._callback("a")(now)
    hass.services.async_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_arm_only_real_future_rest_overtime(monkeypatch):
    runner, hass, _ = setup_runner(monkeypatch, "Disabled")
    now = datetime.now(UTC)
    day = now.date().isoformat()
    runner.options = {
        "rdms_on_switch": "switch.alpha",
        "rdms_off_switch": "switch.beta",
    }
    hass.states = SimpleNamespace(get=lambda _: SimpleNamespace(state="off"))
    events = [
        {
            "id": kind,
            "kind": kind,
            "duty_date": day,
            "scheduled_at": (now + timedelta(hours=i + 1)).isoformat(),
        }
        for i, kind in enumerate(("on", "off"))
    ]
    store = SimpleNamespace(
        last_successful_sync=now.isoformat(),
        sync=SimpleNamespace(conflicts={}),
        records=lambda _: [{}],
    )
    runner.coordinator = SimpleNamespace(
        store=store,
        last_update_success=True,
        time_zone=UTC,
        data={
            "rdms_booking_days": [
                {"date": day, "code": "R", "overtime": {"start_minutes": 1}}
            ],
            "upcoming_rdms_bookings": events,
        },
        async_update_listeners=lambda: None,
    )
    monkeypatch.setattr(
        mod, "async_track_point_in_utc_time", lambda *args: lambda: None
    )
    await runner.async_arm_rest_test(True)
    assert runner.mode == "Commissioning" and set(runner.timers) == {"on", "off"}
    hass.services.async_call.assert_not_awaited()
    runner.stop()


@pytest.mark.asyncio
async def test_watch_does_not_arm_existing_overtime(monkeypatch):
    runner, hass, _ = setup_runner(monkeypatch, "Disabled")
    now = datetime.now(UTC)
    runner.options = {
        "rdms_on_switch": "switch.alpha",
        "rdms_off_switch": "switch.beta",
    }
    hass.states = SimpleNamespace(get=lambda _: SimpleNamespace(state="off"))
    store = SimpleNamespace(
        last_successful_sync=now.isoformat(),
        sync=SimpleNamespace(conflicts={}),
        records=lambda k: [{"id": "existing", "date": now.date().isoformat()}],
    )
    runner.coordinator = SimpleNamespace(
        store=store, time_zone=UTC, async_update_listeners=lambda: None
    )
    await runner.async_watch_rest_test(True)
    await runner._async_check_watch()
    assert runner.mode == "Disabled" and runner.watch_baseline == {"existing"}
    hass.services.async_call.assert_not_awaited()
    await runner.async_disable()
    assert runner.watch_baseline is None


def test_disconnected_authorization_expires_without_production_attestation():
    from custom_components.shift_plus.rdms_config import execution_ready
    from custom_components.shift_plus.rdms_config import test_ready as ready

    now = datetime.now(UTC)
    store = SimpleNamespace(
        last_successful_sync=now.isoformat(),
        sync=SimpleNamespace(conflicts={}),
        records=lambda _: [{}],
    )
    coord = SimpleNamespace(store=store, time_zone=UTC, config={})
    opts = {
        "rdms_on_switch": "switch.test_on",
        "rdms_off_switch": "switch.test_off",
        "rdms_disconnected_test_authorized": True,
        "rdms_test_until": (now + timedelta(minutes=5)).isoformat(),
    }
    assert not live_ready(opts, coord, now)
    assert ready(opts, coord, now)
    assert execution_ready(opts, coord, now)
    assert not execution_ready(opts, coord, now + timedelta(minutes=6))


def test_missed_edited_overtime_does_not_suppress_new_time():
    from custom_components.shift_plus.roster.booking_ledger import BookingLedger

    now = datetime.now(UTC)
    old = {
        "id": "old",
        "duty_date": now.date().isoformat(),
        "kind": "on",
        "scheduled_at": (now - timedelta(minutes=10)).isoformat(),
        "overtime_ids": ["ot"],
        "booking_key": "roster|unit|day|ot|on",
        "status": "missed",
    }
    edited = {
        **old,
        "id": "new",
        "scheduled_at": (now + timedelta(minutes=10)).isoformat(),
    }
    ledger = BookingLedger({"history": {"old": old}})
    ledger.reconcile([edited], now)
    assert "new" in ledger.tasks
    assert not ledger.matching_on(
        {**edited, "kind": "off", "booking_key": "roster|unit|day|ot|off"}
    )


@pytest.mark.asyncio
async def test_unmatched_off_is_recorded_without_relay(monkeypatch):
    runner, hass, _ = setup_runner(monkeypatch, "Live")
    now = datetime.now(UTC)
    runner.coordinator = SimpleNamespace(
        last_update_success=True, async_update_listeners=lambda: None
    )
    monkeypatch.setattr(runner, "_enabled", lambda: True)
    monkeypatch.setattr(mod, "booking_is_current", lambda *args: True)
    runner.ledger.tasks["off"] = {
        "id": "off",
        "kind": "off",
        "duty_date": now.date().isoformat(),
        "scheduled_at": (now - timedelta(seconds=1)).isoformat(),
    }
    await runner._callback("off")(now)
    assert runner.ledger.history["off"]["status"] == "skipped"
    assert runner.ledger.history["off"]["reason"] == "No confirmed matching book-on"
    hass.services.async_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_due_registered_on_is_not_marked_missed_during_refresh(monkeypatch):
    runner, _, _ = setup_runner(monkeypatch, "Simulation")
    now = datetime.now(UTC)
    on = {
        "id": "on",
        "kind": "on",
        "duty_date": now.date().isoformat(),
        "scheduled_at": (now - timedelta(seconds=1)).isoformat(),
    }
    off = {
        "id": "off",
        "kind": "off",
        "duty_date": now.date().isoformat(),
        "scheduled_at": (now + timedelta(minutes=10)).isoformat(),
    }
    runner.coordinator = SimpleNamespace(
        data={
            "upcoming_rdms_bookings": [off],
            "rdms_booking_days": [{"events": [on, off]}],
        },
        booking_schedule_for_display=lambda _: ([], [on, off], []),
        last_update_success=True,
    )
    runner.ledger.tasks["on"] = on
    runner.timers["on"] = (on, lambda: None)
    monkeypatch.setattr(
        mod, "async_track_point_in_utc_time", lambda *args: lambda: None
    )
    await runner.async_reconcile()
    assert "on" in runner.ledger.tasks
    assert "on" not in runner.ledger.history
    assert "on" in runner.timers


@pytest.mark.asyncio
async def test_real_overtime_identity_dispatches_once_and_pairs_off(monkeypatch):
    from custom_components.shift_plus.roster.booking_schedule import (
        rest_overtime_events,
    )
    from custom_components.shift_plus.roster.engine import RosterEngine

    duty = RosterEngine().duty(datetime(2026, 12, 17).date(), "non-core-2", "unit-b")
    events = rest_overtime_events(
        duty,
        [
            {
                "id": "overtime-1797465600000000",
                "start_minutes": 1095,
                "finish_minutes": 1110,
            }
        ],
        leave=None,
        time_zone=UTC,
    )
    runner, _, _ = setup_runner(monkeypatch, "Live")
    runner.coordinator = SimpleNamespace(
        last_update_success=True, async_update_listeners=lambda: None
    )
    runner.options = {
        "rdms_on_switch": "switch.output6",
        "rdms_off_switch": "switch.output5",
        "rdms_pulse_seconds": 2,
    }
    monkeypatch.setattr(runner, "_enabled", lambda: True)
    monkeypatch.setattr(mod, "execution_ready", lambda *args: True)
    monkeypatch.setattr(mod, "test_ready", lambda *args: False)
    monkeypatch.setattr(mod, "booking_is_current", lambda *args: True)
    pulse = AsyncMock(return_value="relay_activated")
    monkeypatch.setattr(mod, "async_book_pulse", pulse)
    clock = SimpleNamespace(now=datetime.fromisoformat(events[0]["scheduled_at"]))
    monkeypatch.setattr(mod.dt_util, "utcnow", lambda: clock.now)
    runner.ledger.tasks.update({e["id"]: e for e in events})
    for event in events:
        clock.now = datetime.fromisoformat(event["scheduled_at"])
        await runner._callback(event["id"])(clock.now)
        await runner._callback(event["id"])(clock.now)
    assert [call.args[1] for call in pulse.await_args_list] == [
        "switch.output6",
        "switch.output5",
    ]
    assert all(r["status"] == "relay_activated" for r in runner.ledger.history.values())
