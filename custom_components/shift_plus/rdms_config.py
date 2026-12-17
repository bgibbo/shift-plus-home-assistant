"""Portable RDMS configuration and explicit live-operation safeguards."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from hashlib import sha256

from homeassistant.util import dt as dt_util

MODES = ("Disabled", "Simulation", "Live")
DEFAULT_PULSE = 2


def mode_for(options):
    """Old simulation settings may migrate, but never imply physical permission."""
    mode = options.get("rdms_mode")
    if mode in MODES:
        return mode
    return "Simulation" if options.get("rdms_simulation") is True else "Disabled"


def roster_digest(coordinator):
    config = coordinator.config
    data = [
        config.get("roster_id"),
        config.get("unit_id"),
        config.get("roster_schedule_settings"),
        config.get("include_tour_briefing"),
    ]
    return sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def relay_settings(options):
    on, off = options.get("rdms_on_switch"), options.get("rdms_off_switch")
    seconds = options.get("rdms_pulse_seconds", DEFAULT_PULSE)
    if (
        not isinstance(on, str)
        or not on.startswith("switch.")
        or not isinstance(off, str)
        or not off.startswith("switch.")
        or on == off
        or isinstance(seconds, bool)
        or not isinstance(seconds, (int, float))
        or not 1 <= seconds <= 10
    ):
        return None
    return {"on": on, "off": off}, seconds


def sync_fresh(store, now):
    try:
        sync = datetime.fromisoformat(store.last_successful_sync)
        return (
            sync.tzinfo is not None
            and -timedelta(minutes=5) <= now - sync <= timedelta(hours=48)
            and not store.sync.conflicts
            and bool(store.records("active_configuration"))
        )
    except (ValueError, TypeError):
        return False


def live_ready(options, coordinator, now=None):
    """Require explicit reconnection and bounded roster verification."""
    now = now or dt_util.utcnow()
    if not options.get("rdms_live_authorized") or not relay_settings(options):
        return False
    try:
        until = date.fromisoformat(str(options["rdms_verified_until"]))
        local_day = now.astimezone(coordinator.time_zone).date()
        if (
            until < local_day
            or not sync_fresh(coordinator.store, now)
            or options.get("rdms_verified_digest") != roster_digest(coordinator)
        ):
            return False
    except (KeyError, ValueError, TypeError):
        return False
    return True


def test_ready(options, coordinator, now=None):
    """Allow explicitly authorized disconnected testing until its fixed deadline."""
    now = now or dt_util.utcnow()
    try:
        until = datetime.fromisoformat(str(options["rdms_test_until"]))
        return (
            options.get("rdms_disconnected_test_authorized") is True
            and until.tzinfo is not None
            and now < until
            and bool(relay_settings(options))
            and sync_fresh(coordinator.store, now)
        )
    except (KeyError, ValueError, TypeError):
        return False


def execution_ready(options, coordinator, now=None):
    """Production verification remains required outside an authorized test."""
    if options.get("rdms_disconnected_test_authorized") is True:
        return test_ready(options, coordinator, now)
    return live_ready(options, coordinator, now)


def booking_is_current(coordinator, event, now):
    """Recalculate against the latest sync and permitted fallback."""
    _, events, warnings = coordinator.booking_schedule_for_display(
        now - timedelta(seconds=15)
    )
    if warnings and not all(
        w.startswith("Times calculated in Home Assistant for simulation.")
        for w in warnings
    ):
        return False
    return any(
        e["id"] == event["id"] and e["scheduled_at"] == event["scheduled_at"]
        for e in events
    )
