from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.core import HomeAssistant

from custom_components.shift_plus.rdms_observer import RdmsObserver


@pytest.mark.asyncio
async def test_observes_only_relay_transitions_and_persists(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = SimpleNamespace(async_update_listeners=Mock())
    observer = RdmsObserver(
        hass,
        "test",
        {"rdms_on_switch": "switch.test_on", "rdms_off_switch": "switch.test_off"},
    )
    stop = await observer.async_start(coordinator)
    relay = "switch.test_on"
    hass.states.async_set(relay, "off")
    hass.states.async_set(relay, "on")
    hass.states.async_set(relay, "off")
    await hass.async_block_till_done()
    assert len(observer.activations) == 1
    assert observer.activations[0]["kind"] == "on"
    assert coordinator.async_update_listeners.called
    stop()
    restored = RdmsObserver(
        hass,
        "test",
        {"rdms_on_switch": "switch.test_on", "rdms_off_switch": "switch.test_off"},
    )
    stop = await restored.async_start(coordinator)
    assert restored.activations == observer.activations
    stop()
