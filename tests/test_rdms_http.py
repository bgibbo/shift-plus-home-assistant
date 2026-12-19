"""Authenticated local HTTP sync using app-generated snapshots and HA storage."""

import base64
import json
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from homeassistant.core import HomeAssistant
from rdms_fixture_support import source_operations

import custom_components.shift_plus.coordinator as coordinator_module
from custom_components.shift_plus.api import SyncView
from custom_components.shift_plus.const import DOMAIN, PROTOCOL_VERSION
from custom_components.shift_plus.coordinator import ShiftPlusCoordinator
from custom_components.shift_plus.rdms_runner import RdmsRunner
from custom_components.shift_plus.roster.engine import RosterEngine
from custom_components.shift_plus.security import sign_request
from custom_components.shift_plus.storage import ShiftPlusStore
from custom_components.shift_plus.sync import SyncState

FIX = Path(__file__).parent / "fixtures" / "rdms_app_snapshot.json"


@pytest.mark.asyncio
async def test_signed_http_sync_edit_cancel_and_restart(tmp_path, monkeypatch):
    now = datetime.fromisoformat("2026-12-16T05:00:00+00:00")
    monkeypatch.setattr(
        coordinator_module.dt_util, "now", lambda tz=None: now.astimezone(tz)
    )
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    hass = HomeAssistant(str(tmp_path))
    hass.config.time_zone = "Europe/Dublin"
    forbidden = AsyncMock(side_effect=AssertionError("Physical services forbidden"))
    monkeypatch.setattr(type(hass.services), "async_call", forbidden)
    store = ShiftPlusStore(hass, "test")
    await store.async_load()
    credential = b"test-only-credential"
    store.paired_devices["phone"] = {
        "credential": base64.b64encode(credential).decode(),
        "entitlement_expires_at": "2099-01-01T00:00:00+00:00",
    }
    entry = SimpleNamespace(
        entry_id="test",
        data={},
        options={},
        pref_disable_polling=True,
        async_on_unload=lambda cb: None,
    )
    coordinator = ShiftPlusCoordinator(hass, entry, store, RosterEngine())
    coordinator.data = await coordinator._async_update_data()
    runner = RdmsRunner(hass, "test")
    coordinator.rdms_runner = runner

    class Refresh:
        last_update_success = True

        async def async_refresh(self):
            coordinator.data = await coordinator._async_update_data()

        def async_update_listeners(self):
            pass

    runtime = SimpleNamespace(store=store, coordinator=Refresh())
    hass.data[DOMAIN] = {"test": runtime}
    app = web.Application()
    app["hass"] = hass

    async def post(request):
        return await SyncView().post(request, "test")

    app.router.add_post("/sync", post)
    phone = SyncState({"replica_id": "phone"})
    async with TestClient(TestServer(app)) as client:
        for index, suffix in enumerate(("", ".edited", ".cancelled")):
            snapshot = json.loads(Path(str(FIX) + suffix).read_text())
            operations = source_operations(phone, snapshot)
            record = phone.local_change("rdms_schedule", "active", snapshot)
            body = json.dumps(
                {
                    "protocol": PROTOCOL_VERSION,
                    "replica_id": "phone",
                    "cursor": 0,
                    "operations": [r.to_dict() for r in ([*operations, record])],
                }
            ).encode()
            nonce, stamp = f"test-{index}", int(time.time())
            headers = {
                "X-Shift-Plus-Device": "phone",
                "X-Shift-Plus-Nonce": nonce,
                "X-Shift-Plus-Timestamp": str(stamp),
                "X-Shift-Plus-Signature": sign_request(
                    credential,
                    operation="sync",
                    entry_id="test",
                    device_id="phone",
                    nonce=nonce,
                    timestamp=stamp,
                    body=body,
                ),
            }
            response = await client.post("/sync", data=body, headers=headers)
            assert response.status == 200, await response.text()
            if index == 0:
                await runner.async_start(coordinator)
            else:
                await runner.async_reconcile()
            expected = {e["id"]: e for r in snapshot["days"] for e in r["events"]}
            assert all(
                all(e[field] == value for field, value in expected[key].items())
                for key, e in runner.ledger.tasks.items()
                if key in expected
            )
            assert set(expected).issubset(runner.ledger.tasks)
            if index == 2:
                assert not any(
                    e["duty_date"] == "2026-12-16" for e in runner.ledger.tasks.values()
                )
            replay = await client.post("/sync", data=body, headers=headers)
            assert replay.status == 409
    runner.stop()
    forbidden.assert_not_awaited()
