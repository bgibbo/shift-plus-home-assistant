"""UI configuration flow for Shift +."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import CONF_ROSTER_ID, CONF_UNIT_ID, DOMAIN, NAME
from .rdms_config import mode_for, relay_settings, roster_digest


class ShiftPlusConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            await self.async_set_unique_id(DOMAIN)
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title=user_input["name"],
                data={
                    "name": user_input["name"],
                    CONF_ROSTER_ID: "core",
                    CONF_UNIT_ID: "unit-a",
                },
            )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required("name", default=NAME): str}),
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return ShiftPlusOptionsFlow()


class ShiftPlusOptionsFlow(config_entries.OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        opts = dict(self.config_entry.options)
        runtime = self.config_entry.runtime_data
        errors = {}
        if user_input is not None:
            previous = dict(opts)
            opts.update(user_input)
            if any(
                opts.get(k) != previous.get(k)
                for k in ("rdms_on_switch", "rdms_off_switch", "rdms_pulse_seconds")
            ):
                opts["rdms_mode"] = "Disabled"
            if opts.get("rdms_live_authorized"):
                opts.pop("rdms_disconnected_test_authorized", None)
                opts.pop("rdms_test_until", None)
                if not relay_settings(opts) or not opts.get("rdms_verified_until"):
                    errors["base"] = "invalid_rdms_configuration"
                else:
                    opts["rdms_verified_digest"] = roster_digest(runtime.coordinator)
            else:
                opts.pop("rdms_verified_digest", None)
                if mode_for(opts) == "Live":
                    opts["rdms_mode"] = "Disabled"
            if not errors:
                return self.async_create_entry(title="", data=opts)
        switch = selector.EntitySelector(selector.EntitySelectorConfig(domain="switch"))
        notify = selector.EntitySelector(selector.EntitySelectorConfig(domain="notify"))
        schema = {
            vol.Optional("rdms_on_switch"): switch,
            vol.Optional("rdms_off_switch"): switch,
            vol.Optional("rdms_audit_notify"): notify,
            vol.Optional("rdms_alert_notify"): str,
            vol.Required(
                "rdms_pulse_seconds", default=opts.get("rdms_pulse_seconds", 2)
            ): vol.All(vol.Coerce(float), vol.Range(min=1, max=10)),
            vol.Optional("rdms_verified_until"): selector.DateSelector(),
            vol.Required("rdms_live_authorized", default=False): bool,
        }
        schema = self.add_suggested_values_to_schema(vol.Schema(schema), opts)
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "status": runtime.pairing_status.replace("_", " ").title(),
                "paired_devices": str(
                    sum(
                        not d.get("revoked")
                        for d in runtime.store.paired_devices.values()
                    )
                ),
            },
        )
