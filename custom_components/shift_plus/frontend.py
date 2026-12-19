"""Frontend resource registration for the Shift + roster card."""

from __future__ import annotations

import csv
import io
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.helpers.start import async_at_started

from .const import DOMAIN
from .rdms_history import duty_history, read_duty_csv

_LOGGER = logging.getLogger(__name__)
ROSTER_CARD_VERSION = "2026.12.19.1"
FRONTEND_STATIC_URL = f"/{DOMAIN}/shift-plus-roster-card.js"
FRONTEND_RESOURCE_URL = f"{FRONTEND_STATIC_URL}?v={ROSTER_CARD_VERSION}"
_FRONTEND_RESOURCE = {"url": FRONTEND_RESOURCE_URL, "res_type": "module"}


def read_booking_audit():
    """Read only the existing RDMS audit file, with a bounded tail."""
    try:
        with open("/config/RDMS_Log.csv", "rb") as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - 1024 * 1024))
            if size > 1024 * 1024:
                stream.readline()
            text = stream.read().decode("utf-8-sig", errors="replace")
    except OSError:
        return {"available": False, "records": []}
    records = []
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 3 or row[1].strip() not in (
            "RDMS_AUDIT_LOG_ON",
            "RDMS_AUDIT_LOG_OFF",
        ):
            continue
        try:
            stamp = datetime.fromisoformat(row[0].strip())
            if stamp.tzinfo is None:
                continue
        except ValueError:
            continue
        result = next((v.strip() for v in row[6:] if v.strip()), "Result not recorded")
        if "simulat" in result.lower():
            continue
        records.append(
            {
                "at": stamp.isoformat(),
                "kind": "on" if row[1].strip().endswith("_ON") else "off",
                "result": result,
            }
        )
    records.sort(
        key=lambda r: datetime.fromisoformat(r["at"]).timestamp(), reverse=True
    )
    return {"available": True, "records": records[:500]}


class BookingAuditView(HomeAssistantView):
    """Authenticated, read-only presentation of the existing audit log."""

    url = "/api/shift_plus/booking-audit"
    name = "api:shift_plus:booking_audit"
    requires_auth = True

    async def get(self, request):
        hass = request.app["hass"]
        result = await hass.async_add_executor_job(read_booking_audit)
        csv_records, plans = await hass.async_add_executor_job(
            read_duty_csv, "/config/RDMS_Log.csv", hass.config.time_zone
        )
        physical_records = []
        entries = hass.data.get(DOMAIN, {})
        for runtime in entries.values():
            runner = getattr(runtime, "rdms_runner", None)
            if runner is None:
                continue
            physical = (
                runner.ledger.history
                if not runner.simulate
                else runner.physical_history
            )
            physical_records.extend(physical.values())
            simulated = runner.ledger.history if runner.simulate else runner.sim_history
            for records, category in (
                (physical, "physical"),
                (simulated, "simulation"),
            ):
                for record in records.values():
                    if record.get("status") not in (
                        "simulated",
                        "relay_activated",
                        "failed",
                        "uncertain",
                        "missed",
                        "blocked",
                        "skipped",
                    ):
                        continue
                    result["records"].append(
                        {
                            "at": record.get("relay_on_at")
                            or record.get("completed_at")
                            or record.get("recorded_at"),
                            "kind": record["kind"],
                            "result": record["status"]
                            + (": " + record["reason"] if record.get("reason") else ""),
                            "category": "commissioning"
                            if record.get("commissioning")
                            else "authorized_test"
                            if record.get("authorized_test")
                            else category,
                        }
                    )
            result["available"] = True
        result["duties"] = duty_history(
            csv_records, plans, physical_records, hass.config.time_zone
        )
        result["records"].sort(key=lambda r: r.get("at") or "", reverse=True)
        return web.json_response(result[:500] if isinstance(result, list) else result)


async def async_setup_frontend(hass: Any) -> None:
    """Serve the card and register it with storage-mode Lovelace dashboards."""
    hass.http.register_view(BookingAuditView)
    path = Path(__file__).parent / "frontend" / "shift-plus-roster-card.js"
    await hass.http.async_register_static_paths(
        [StaticPathConfig(FRONTEND_STATIC_URL, str(path), cache_headers=False)]
    )
    async_at_started(hass, async_ensure_lovelace_resource)


async def async_ensure_lovelace_resource(hass: Any) -> None:
    """Register one module resource when Lovelace uses storage mode."""
    lovelace = hass.data.get("lovelace")
    resources = (
        lovelace.get("resources") if isinstance(lovelace, dict)
        else getattr(lovelace, "resources", None)
    )
    if resources is None or not hasattr(resources, "async_create_item"):
        _LOGGER.info(
            "Shift + roster card is served at %s; add it to YAML Lovelace resources "
            "if you use a YAML dashboard",
            FRONTEND_RESOURCE_URL,
        )
        return
    if not resources.loaded:
        await resources.async_load()
        resources.loaded = True
    existing = next(
        (
            item
            for item in resources.async_items()
            if item.get("url") == FRONTEND_RESOURCE_URL
        ),
        None,
    )
    if existing is None:
        legacy = next(
            (
                item
                for item in resources.async_items()
                if item.get("url", "").split("?", 1)[0] == FRONTEND_STATIC_URL
            ),
            None,
        )
        if legacy is not None:
            if hasattr(resources, "async_update_item"):
                await resources.async_update_item(
                    legacy["id"], {"url": FRONTEND_RESOURCE_URL}
                )
            return

        existing = await resources.async_create_item(_FRONTEND_RESOURCE)
        hass.data[DOMAIN]["frontend_resource_id"] = existing.get("id")


async def async_remove_frontend_resource(hass: Any) -> None:
    """Remove only the resource this integration created on final unload."""
    resource_id = hass.data.get(DOMAIN, {}).pop("frontend_resource_id", None)
    lovelace = hass.data.get("lovelace")
    resources = (
        lovelace.get("resources") if isinstance(lovelace, dict)
        else getattr(lovelace, "resources", None)
    )
    if (
        resource_id
        and resources is not None
        and hasattr(resources, "async_delete_item")
    ):
        await resources.async_delete_item(resource_id)
