from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.shift_plus import rdms_watchdog as mod
from custom_components.shift_plus.rdms_config import live_ready
from custom_components.shift_plus.roster.booking_ledger import BookingLedger


def test_roster_changes_and_sync_age_do_not_require_reauthorization():
    from custom_components.shift_plus.roster.engine import RosterEngine

    now = datetime.now(UTC)
    store = SimpleNamespace(
        last_successful_sync=now.isoformat(),
        sync=SimpleNamespace(conflicts={}),
        records=lambda _: [{}],
    )
    coordinator = SimpleNamespace(
        store=store,
        time_zone=UTC,
        engine=RosterEngine(),
        config={"roster_id": "non-core-2", "unit_id": "unit-b"},
    )
    options = {"rdms_on_switch": "switch.on", "rdms_off_switch": "switch.off"}
    assert live_ready(options, coordinator, now)
    coordinator.config["unit_id"] = "unit-a"
    assert live_ready(options, coordinator, now + timedelta(days=180))


@pytest.mark.asyncio
async def test_missing_dispatch_notifies_once_and_never_operates_relays(monkeypatch):
    now = datetime.now(UTC)
    disk = SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()
    )
    monkeypatch.setattr(mod, "Store", lambda *args: disk)
    monkeypatch.setattr(mod, "async_track_time_interval", lambda *args: lambda: None)
    monkeypatch.setattr(
        mod, "async_track_point_in_utc_time", lambda *args: lambda: None
    )
    monkeypatch.setattr(mod.dt_util, "utcnow", lambda: now)
    event = {
        "id": "missing",
        "kind": "on",
        "scheduled_at": (now - timedelta(seconds=20)).isoformat(),
    }
    hass = SimpleNamespace(services=SimpleNamespace(async_call=AsyncMock()))
    runner = SimpleNamespace(
        mode="Live",
        options={"rdms_alert_notify": "notify.mobile_app_phone"},
        coordinator=SimpleNamespace(
            booking_schedule_for_execution=lambda _: [], time_zone=UTC
        ),
        ledger=BookingLedger(),
        block_reason=lambda: None,
    )
    watch = mod.RdmsWatchdog(hass, "test", runner)
    watch.expected["missing"] = event
    await watch.async_scan()
    await watch.async_scan()
    assert hass.services.async_call.await_count == 2
    assert hass.services.async_call.await_args_list[0].args[:2] == (
        "persistent_notification",
        "create",
    )
    assert hass.services.async_call.await_args.args[:2] == (
        "notify",
        "mobile_app_phone",
    )
    assert "missing" in watch.alerted


@pytest.mark.asyncio
async def test_blocked_notification_retries_after_service_failure(monkeypatch):
    disk = SimpleNamespace(async_save=AsyncMock())
    monkeypatch.setattr(mod, "Store", lambda *args: disk)
    hass = SimpleNamespace(
        services=SimpleNamespace(async_call=AsyncMock(side_effect=RuntimeError()))
    )
    runner = SimpleNamespace(
        mode="Live",
        options={"rdms_alert_notify": "notify.mobile_app_phone"},
        coordinator=SimpleNamespace(
            booking_schedule_for_execution=lambda _: [], time_zone=UTC
        ),
        ledger=BookingLedger(),
        block_reason=lambda: "Roster sync stale",
    )
    watch = mod.RdmsWatchdog(hass, "test", runner)
    await watch.async_scan()
    assert watch.readiness_alert is None
