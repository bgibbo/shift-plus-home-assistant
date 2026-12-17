"""Master automatic-booking switch."""

from homeassistant.components.switch import SwitchEntity
from homeassistant.exceptions import HomeAssistantError

from .entity import ShiftPlusEntity
from .rdms_control import async_change_mode


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([RdmsMasterSwitch(entry)])


class RdmsMasterSwitch(ShiftPlusEntity, SwitchEntity):
    _attr_name = "RDMS Automatic Bookings"
    _attr_icon = "mdi:calendar-check"

    def __init__(self, entry):
        super().__init__(entry.runtime_data.coordinator, "rdms_automatic_bookings")
        self.entry = entry

    @property
    def is_on(self):
        return self.entry.runtime_data.rdms_runner.effective_mode != "Disabled"

    async def async_turn_on(self, **kwargs):
        mode = self.entry.options.get("rdms_resume_mode", "Simulation")
        if mode not in ("Simulation", "Live"):
            mode = "Simulation"
        try:
            await async_change_mode(self.hass, self.entry, mode)
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err

    async def async_turn_off(self, **kwargs):
        await async_change_mode(self.hass, self.entry, "Disabled")
