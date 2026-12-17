"""Read-only observation of configured RDMS relay state transitions."""

import asyncio

from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store

from .rdms_config import relay_settings


class RdmsObserver:
    def __init__(self, hass, entry_id, options=None):
        self.hass = hass
        self.store = Store(hass, 1, f"shift_plus_rdms_observed.{entry_id}")
        settings = relay_settings(options or {})
        self.relays = {v: k for k, v in settings[0].items()} if settings else {}
        self.activations = []
        self.lock = asyncio.Lock()

    async def async_start(self, coordinator):
        self.activations = await self.store.async_load() or []
        self.coordinator = coordinator
        if not self.relays:
            return lambda: None
        return async_track_state_change_event(
            self.hass, list(self.relays), self._changed
        )

    async def _changed(self, event):
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if not old or not new or old.state != "off" or new.state != "on":
            return
        entity = event.data["entity_id"]
        async with self.lock:
            self.activations.insert(
                0,
                {
                    "kind": self.relays[entity],
                    "entity_id": entity,
                    "completed_at": new.last_changed.isoformat(),
                    "status": "observed_relay_on",
                },
            )
            self.activations = self.activations[:10]
            await self.store.async_save(self.activations)
            self.coordinator.async_update_listeners()
