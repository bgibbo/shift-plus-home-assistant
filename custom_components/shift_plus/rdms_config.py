"""Portable RDMS configuration and explicit live-operation safeguards."""

from __future__ import annotations

from homeassistant.util import dt as dt_util

MODES = ("Disabled", "Simulation", "Live")
DEFAULT_PULSE = 2


def mode_for(options):
    """Old simulation settings may migrate, but never imply physical permission."""
    mode = options.get("rdms_mode")
    if mode in MODES:
        return mode
    return "Simulation" if options.get("rdms_simulation") is True else "Disabled"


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


def live_ready(options, coordinator, now=None):
    """Production needs configured relays and a stored, valid recurring roster."""
    if not relay_settings(options) or not coordinator.store.records(
        "active_configuration"
    ):
        return False
    try:
        config = coordinator.config
        coordinator.engine.duty(
            (now or dt_util.utcnow()).astimezone(coordinator.time_zone).date(),
            config["roster_id"],
            config["unit_id"],
        )
        return True
    except (KeyError, ValueError, TypeError):
        return False


def execution_ready(options, coordinator, now=None):
    """Normal operation has no recurring authorization or sync deadline."""
    return live_ready(options, coordinator, now)


def booking_is_current(coordinator, event, now):
    """Revalidate against the stored schedule, including recoverable recent tasks."""
    return any(
        e["id"] == event["id"] and e["scheduled_at"] == event["scheduled_at"]
        for e in coordinator.booking_schedule_for_execution(now)
    )
