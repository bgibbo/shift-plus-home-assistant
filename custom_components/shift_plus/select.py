"""Backend operating-mode selector for RDMS."""

from homeassistant.components.select import SelectEntity
from homeassistant.exceptions import HomeAssistantError

from .entity import ShiftPlusEntity
from .rdms_config import MODES
from .rdms_control import async_change_mode


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([RdmsModeSelect(entry)])


class RdmsModeSelect(ShiftPlusEntity, SelectEntity):
    _attr_name = "RDMS Booking Mode"
    _attr_options = list(MODES)
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, entry):
        super().__init__(entry.runtime_data.coordinator, "rdms_booking_mode")
        self.entry = entry

    @property
    def current_option(self):
        return self.entry.runtime_data.rdms_runner.effective_mode

    async def async_select_option(self, option):
        try:
            await async_change_mode(self.hass, self.entry, option)
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
