"""Shared backend for RDMS dashboard controls."""

from .rdms_config import live_ready, mode_for


async def async_change_mode(hass, entry, mode):
    if mode not in ("Disabled", "Simulation", "Live"):
        raise ValueError("Invalid RDMS mode")
    runtime = entry.runtime_data
    if mode == "Live" and not live_ready(entry.options, runtime.coordinator):
        raise ValueError(
            "Configure switches, confirm reconnection and verify the roster first"
        )
    options = dict(entry.options)
    previous = mode_for(options)
    if mode != "Disabled":
        options["rdms_resume_mode"] = mode
    elif previous != "Disabled":
        options["rdms_resume_mode"] = previous
    options["rdms_mode"] = mode
    await runtime.rdms_runner.async_disable()
    hass.config_entries.async_update_entry(entry, options=options)
