"""Independent, persistent notification checks for RDMS booking attempts."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)
GRACE = timedelta(seconds=15)
RETENTION = timedelta(hours=48)
FAILURES = {"missed", "blocked", "skipped", "failed", "uncertain"}


class RdmsWatchdog:
    """Observe deadlines independently of the physical dispatch callbacks."""

    def __init__(self, hass, entry_id, runner):
        self.hass = hass
        self.runner = runner
        self.store = Store(hass, 1, f"shift_plus_rdms_watchdog.{entry_id}")
        self.expected = {}
        self.alerted = {}
        self.readiness_alert = None
        self.lock = asyncio.Lock()
        self.interval_cancel = None
        self.deadline_cancel = None
        self.stopped = False

    async def async_start(self):
        data = await self.store.async_load() or {}
        self.expected = data.get("expected", {})
        self.alerted = data.get("alerted", {})
        self.readiness_alert = data.get("readiness_alert")
        self.interval_cancel = async_track_time_interval(
            self.hass, self._tick, timedelta(seconds=30)
        )
        await self.async_scan()

    async def _tick(self, _now):
        await self.async_scan()

    async def _notify(self, title, message):
        service = self.runner.options.get("rdms_alert_notify")
        # Always keep a persistent notice, even when the phone service succeeds.
        from hashlib import sha256

        notice_id = (
            "rdms_failure_" + sha256((title + message).encode()).hexdigest()[:20]
        )
        try:
            await self.hass.services.async_call(
                "persistent_notification",
                "create",
                {"title": title, "message": message, "notification_id": notice_id},
                blocking=True,
            )
        except Exception:
            _LOGGER.exception("RDMS persistent notification failed")
        try:
            if not isinstance(service, str) or not service.startswith(
                "notify.mobile_app_"
            ):
                raise ValueError("A mobile app notification service is not configured")
            await self.hass.services.async_call(
                "notify",
                service.split(".", 1)[1],
                {
                    "title": title,
                    "message": message,
                    "data": {"priority": "high", "ttl": 0, "channel": "alarm_stream"},
                },
                blocking=True,
            )
            return True
        except Exception:
            _LOGGER.exception("RDMS phone notification failed")
            return False

    async def async_scan(self):
        async with self.lock:
            if self.stopped:
                return
            now = dt_util.utcnow()
            if self.deadline_cancel:
                self.deadline_cancel()
                self.deadline_cancel = None
            if self.runner.mode != "Live" and not (
                self.runner.mode == "Disabled"
                and self.runner.options.get("rdms_live_authorized")
            ):
                return
            ledger = self.runner.ledger
            current = {
                e["id"]: e
                for e in self.runner.coordinator.data.get("upcoming_rdms_bookings", [])
            }
            # Cancel obsolete future expectations, preserving past evidence.
            for key, event in list(self.expected.items()):
                when = datetime.fromisoformat(event["scheduled_at"])
                if now - when > RETENTION or (when > now and key not in current):
                    self.expected.pop(key, None)
                    self.alerted.pop(key, None)
            self.expected.update(current)
            for key, event in ledger.history.items():
                if event.get("status") in FAILURES:
                    when = datetime.fromisoformat(event["scheduled_at"])
                    if now - when <= RETENTION:
                        self.expected.setdefault(key, event)
            reason = self.runner.block_reason() if self.runner.mode == "Live" else None
            if reason:
                if self.readiness_alert != reason and await self._notify(
                    "RDMS automatic bookings blocked", reason
                ):
                    self.readiness_alert = reason
            else:
                self.readiness_alert = None
            deadlines = []
            for key, event in self.expected.items():
                if key in self.alerted:
                    continue
                when = datetime.fromisoformat(event["scheduled_at"])
                record = ledger.history.get(key, {})
                status = record.get("status")
                if status == "relay_activated":
                    continue
                if status in FAILURES:
                    detail = record.get("reason") or f"Recorded status: {status}"
                elif now >= when + GRACE:
                    detail = (
                        "Automatic bookings were switched off"
                        if self.runner.mode == "Disabled"
                        else "No confirmed relay activation recorded by the deadline"
                    )
                else:
                    deadlines.append(when + GRACE)
                    continue
                local = when.astimezone(self.runner.coordinator.time_zone)
                message = (
                    f"Book-{event['kind']} scheduled {local:%a %d %b %H:%M}: "
                    f"{detail}. No overdue pulse will be replayed."
                )
                if await self._notify("RDMS booking failure", message):
                    self.alerted[key] = now.isoformat()
            await self.store.async_save(
                {
                    "expected": self.expected,
                    "alerted": self.alerted,
                    "readiness_alert": self.readiness_alert,
                }
            )
            if deadlines and not self.stopped:
                self.deadline_cancel = async_track_point_in_utc_time(
                    self.hass, self._tick, min(deadlines)
                )

    def stop(self):
        self.stopped = True
        if self.interval_cancel:
            self.interval_cancel()
        if self.deadline_cancel:
            self.deadline_cancel()
