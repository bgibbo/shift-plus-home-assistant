"""Persistent RDMS scheduling with explicit, portable physical-output controls."""

from __future__ import annotations

import asyncio
import csv
import io
from datetime import datetime, timedelta

from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .rdms_config import (
    booking_is_current,
    execution_ready,
    mode_for,
    relay_settings,
    test_ready,
)
from .roster.booking_ledger import BookingLedger


async def async_book_pulse(hass, entity, seconds, observations):
    """Always attempt release, including when activation fails."""
    state = hass.states.get(entity)
    if state is None or state.state != "off":
        raise RuntimeError("Switch unavailable or already on")
    observed = False
    try:
        await hass.services.async_call(
            "switch", "turn_on", {"entity_id": entity}, blocking=True
        )
        state = hass.states.get(entity)
        observed = state is not None and state.state == "on"
        if observed:
            observations["relay_on_at"] = state.last_changed.isoformat()
        await asyncio.sleep(seconds)
        state = hass.states.get(entity)
        if state and state.state == "on":
            observed = True
            observations["relay_on_at"] = state.last_changed.isoformat()
    finally:
        await hass.services.async_call(
            "switch", "turn_off", {"entity_id": entity}, blocking=True
        )
    state = hass.states.get(entity)
    for _ in range(10):
        if state and state.state == "off":
            break
        await asyncio.sleep(0.1)
        state = hass.states.get(entity)
    if state and state.state == "off":
        observations["relay_off_at"] = state.last_changed.isoformat()
    return (
        "relay_activated"
        if observed and state and state.state == "off"
        else "uncertain"
    )


def audit_message(event, outcome, commissioning=False):
    """Keep the existing CSV audit format while distinguishing execution outcomes."""
    stream = io.StringIO()
    csv.writer(stream, lineterminator="").writerow(
        [
            event.get("relay_on_at")
            or event.get("completed_at")
            or dt_util.utcnow().isoformat(),
            "RDMS_AUDIT_LOG_" + event["kind"].upper(),
            "DutyDate " + event["duty_date"],
            "",
            "Scheduled " + event["scheduled_at"],
            "Event " + event["id"],
            ("Commissioning test. " if commissioning else "")
            + "Outcome "
            + outcome
            + "; RDMS acceptance unconfirmed"
            + (
                "; Relay off " + event["relay_off_at"]
                if event.get("relay_off_at")
                else ""
            ),
        ]
    )
    return stream.getvalue()


class RdmsRunner:
    def __init__(self, hass, entry_id, *, options=None, simulate=None):
        self.hass = hass
        self.options = dict(options or {})
        if simulate is not None:
            self.options["rdms_mode"] = "Simulation" if simulate else "Disabled"
        self.mode = mode_for(self.options)
        self.simulate = self.mode == "Simulation"
        suffix = ".simulation" if self.simulate else ""
        self.store = Store(hass, 1, f"shift_plus_rdms.{entry_id}{suffix}")
        self.sim_store = Store(hass, 1, f"shift_plus_rdms.{entry_id}.simulation")
        self.ledger = BookingLedger()
        self.sim_history = {}
        self.physical_history = {}
        self.physical_store = Store(hass, 1, f"shift_plus_rdms.{entry_id}")
        self.test_ids = set()
        self.watch_baseline = None
        self.watch_day = None
        self.watch_busy = False
        self.timers = {}
        self.lock = asyncio.Lock()
        self.stopped = False
        self.expiry_cancel = None
        self.entry_id = entry_id

    async def async_start(self, coordinator):
        self.ledger = BookingLedger(await self.store.async_load())
        self.ledger.recover()
        self.sim_history = (await self.sim_store.async_load() or {}).get("history", {})
        self.physical_history = (await self.physical_store.async_load() or {}).get(
            "history", {}
        )
        self.coordinator = coordinator
        await self.store.async_save(self.ledger.snapshot())
        await self.async_reconcile()
        self.remove_listener = coordinator.async_add_listener(self._updated)
        if (
            self.mode == "Live"
            and self.options.get("rdms_disconnected_test_authorized")
            and self._enabled()
        ):
            until = datetime.fromisoformat(self.options["rdms_test_until"])
            self.expiry_cancel = async_track_point_in_utc_time(
                self.hass, self._async_test_expired, until
            )
        elif self.mode == "Live" and not self._enabled():
            await self._async_test_expired(None)

    async def _async_test_expired(self, _now):
        """Stop execution and persist OFF when authorization is no longer valid."""
        await self.async_disable()
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry:
            options = dict(entry.options)
            options["rdms_mode"] = "Disabled"
            options.pop("rdms_disconnected_test_authorized", None)
            options.pop("rdms_test_until", None)
            self.hass.config_entries.async_update_entry(entry, options=options)
        self.coordinator.async_update_listeners()

    def _updated(self):
        if not self.stopped:
            self.hass.async_create_task(self.async_reconcile())
            if self.watch_baseline is not None and not self.watch_busy:
                self.hass.async_create_task(self._async_check_watch())

    def _cancel_timers(self):
        for _, cancel in self.timers.values():
            cancel()
        self.timers.clear()

    @property
    def effective_mode(self):
        if self.mode == "Live" and not execution_ready(self.options, self.coordinator):
            return "Disabled"
        return self.mode

    def _enabled(self):
        return (
            self.mode == "Commissioning"
            or self.mode == "Simulation"
            or (self.mode == "Live" and execution_ready(self.options, self.coordinator))
        )

    async def async_reconcile(self):
        async with self.lock:
            if self.stopped:
                return
            now = dt_util.utcnow()
            events = list(self.coordinator.data["upcoming_rdms_bookings"])
            if self.timers:
                _, recent, _ = self.coordinator.booking_schedule_for_display(
                    now - timedelta(seconds=2)
                )
                events.extend(recent)
            if self.mode == "Commissioning":
                events = [e for e in events if e["id"] in self.test_ids]
            by_id = {e["id"]: e for e in events}
            if self.mode == "Commissioning" and not self.test_ids.issubset(by_id):
                self.mode = "Disabled"
                self.test_ids.clear()
            live_due = set()
            for key, (event, cancel) in list(self.timers.items()):
                current = by_id.get(key)
                if (
                    not self._enabled()
                    or not current
                    or current["scheduled_at"] != event["scheduled_at"]
                    or now - datetime.fromisoformat(event["scheduled_at"])
                    > timedelta(seconds=2)
                ):
                    cancel()
                    del self.timers[key]
                elif datetime.fromisoformat(event["scheduled_at"]) <= now:
                    live_due.add(key)
            self.ledger.reconcile(by_id.values(), now, live_due=live_due)
            await self.store.async_save(self.ledger.snapshot())
            if not self._enabled():
                self._cancel_timers()
                return
            for key, event in self.ledger.tasks.items():
                when = datetime.fromisoformat(event["scheduled_at"])
                if key not in self.timers and when > dt_util.utcnow():
                    cancel = async_track_point_in_utc_time(
                        self.hass, self._callback(key), when
                    )
                    self.timers[key] = (event, cancel)

    async def async_disable(self):
        """Stop timers immediately; leave the calculated schedule intact."""
        async with self.lock:
            if self.expiry_cancel:
                self.expiry_cancel()
                self.expiry_cancel = None
            self.mode = "Disabled"
            self.simulate = False
            self.watch_baseline = None
            self._cancel_timers()

    def _callback(self, key):
        async def run(_now):
            async with self.lock:
                self.timers.pop(key, None)
                if self.stopped or not self._enabled():
                    return
                if self.mode == "Commissioning":
                    from .rdms_config import sync_fresh

                    if not sync_fresh(self.coordinator.store, dt_util.utcnow()):
                        self.mode = "Disabled"
                        self.test_ids.clear()
                        self._cancel_timers()
                        return
                pending = self.ledger.tasks.get(key)
                if not pending or not self.coordinator.last_update_success:
                    return
                if not booking_is_current(self.coordinator, pending, dt_util.utcnow()):
                    self.ledger.tasks.pop(key, None)
                    await self.store.async_save(self.ledger.snapshot())
                    return
                event = self.ledger.claim(key, dt_util.utcnow())
                if event is None:
                    await self.store.async_save(self.ledger.snapshot())
                    return
                await self.store.async_save(self.ledger.snapshot())
                observations = {}
                if self.mode == "Simulation":
                    outcome = "simulated"
                else:
                    settings = relay_settings(self.options)
                    if not settings or (
                        self.mode != "Commissioning"
                        and not execution_ready(self.options, self.coordinator)
                    ):
                        outcome = "failed"
                    else:
                        switches, seconds = settings
                        try:
                            outcome = await async_book_pulse(
                                self.hass,
                                switches[event["kind"]],
                                seconds,
                                observations,
                            )
                        except Exception:
                            outcome = "uncertain"
                self.ledger.history[key].update(observations)
                if self.mode == "Commissioning":
                    self.ledger.history[key]["commissioning"] = True
                if self.mode == "Live" and test_ready(self.options, self.coordinator):
                    self.ledger.history[key]["authorized_test"] = True
                self.ledger.finish(key, outcome, dt_util.utcnow())
                await self.store.async_save(self.ledger.snapshot())
                notify = self.options.get("rdms_audit_notify")
                if notify and self.mode in ("Live", "Commissioning"):
                    try:
                        await self.hass.services.async_call(
                            "notify",
                            "send_message",
                            {
                                "entity_id": notify,
                                "message": audit_message(
                                    self.ledger.history[key],
                                    outcome,
                                    self.mode == "Commissioning",
                                ),
                            },
                            blocking=True,
                        )
                    except Exception:
                        self.ledger.history[key]["external_audit"] = "uncertain"
                        await self.store.async_save(self.ledger.snapshot())
                if self.mode == "Commissioning":
                    self.test_ids.discard(key)
                    if not self.test_ids or outcome != "relay_activated":
                        self.test_ids.clear()
                        self.mode = "Disabled"
                        self._cancel_timers()
                        self.coordinator.async_update_listeners()

        return run

    async def async_watch_rest_test(self, disconnected):
        """Wait for one newly synchronized rest-overtime entry, until local midnight."""
        from .rdms_config import sync_fresh

        now = dt_util.utcnow()
        if (
            disconnected is not True
            or self.mode != "Disabled"
            or not relay_settings(self.options)
            or not sync_fresh(self.coordinator.store, now)
        ):
            raise ValueError(
                "Disable bookings, configure switches, sync and confirm disconnection"
            )
        switches, _ = relay_settings(self.options)
        if any(
            not self.hass.states.get(e) or self.hass.states.get(e).state != "off"
            for e in switches.values()
        ):
            raise ValueError("Both switches must be available and off")
        self.watch_baseline = {
            r["id"] for r in self.coordinator.store.records("overtime")
        }
        self.watch_day = now.astimezone(self.coordinator.time_zone).date().isoformat()
        self.coordinator.async_update_listeners()

    async def _async_check_watch(self):
        if self.watch_busy or self.watch_baseline is None:
            return
        self.watch_busy = True
        try:
            day = (
                dt_util.utcnow()
                .astimezone(self.coordinator.time_zone)
                .date()
                .isoformat()
            )
            if day != self.watch_day or self.mode != "Disabled":
                self.watch_baseline = None
                return
            new = [
                r
                for r in self.coordinator.store.records("overtime")
                if r.get("date") == day and r.get("id") not in self.watch_baseline
            ]
            if len(new) != 1:
                return
            row = next(
                (
                    r
                    for r in self.coordinator.data["rdms_booking_days"]
                    if r.get("date") == day
                ),
                None,
            )
            if (
                not row
                or row.get("code") != "R"
                or not row.get("overtime")
                or row.get("leave")
            ):
                return
            self.watch_baseline = None
            try:
                await self.async_arm_rest_test(True, overtime_id=new[0]["id"])
            except ValueError:
                # A changed or overdue duty must be explicitly re-armed.
                self.mode = "Disabled"
        finally:
            self.watch_busy = False
            if self.watch_baseline is None:
                self.coordinator.async_update_listeners()

    async def async_arm_rest_test(self, disconnected, overtime_id=None):
        """Arm today's synchronized overtime-only duty."""
        if (
            disconnected is not True
            or self.mode != "Disabled"
            or not relay_settings(self.options)
        ):
            raise ValueError(
                "Disable bookings, configure switches and confirm disconnection"
            )
        now = dt_util.utcnow()
        store = self.coordinator.store
        from .rdms_config import sync_fresh

        if not sync_fresh(store, now) or not self.coordinator.last_update_success:
            raise ValueError("A recent, conflict-free synchronization is required")
        day = now.astimezone(self.coordinator.time_zone).date().isoformat()
        rows = self.coordinator.data["rdms_booking_days"]
        row = next((r for r in rows if r.get("date") == day), None)
        if (
            not row
            or row.get("code") != "R"
            or not row.get("overtime")
            or row.get("leave")
        ):
            raise ValueError("No overtime-only rest duty today")
        events = [
            e
            for e in self.coordinator.data["upcoming_rdms_bookings"]
            if e.get("duty_date") == day
        ]
        if overtime_id is not None:
            events = [e for e in events if e.get("overtime_ids") == [overtime_id]]
        elif any(e.get("overtime_ids") and len(e["overtime_ids"]) != 1 for e in events):
            raise ValueError("Overlapping overtime cannot be used for a physical test")
        if (
            len(events) != 2
            or {e["kind"] for e in events} != {"on", "off"}
            or any(datetime.fromisoformat(e["scheduled_at"]) <= now for e in events)
        ):
            raise ValueError("Both test bookings must still be in the future")
        async with self.lock:
            if self.mode != "Disabled":
                raise ValueError("Bookings are already enabled")
            switches, _ = relay_settings(self.options)
            if any(
                not self.hass.states.get(e) or self.hass.states.get(e).state != "off"
                for e in switches.values()
            ):
                raise ValueError("Both switches must be available and off")
            if any(
                e["id"] in self.ledger.history
                or any(
                    r.get("duty_date") == day and r.get("kind") == e["kind"]
                    for r in self.ledger.history.values()
                )
                for e in events
            ):
                raise ValueError("A booking for this duty was already recorded")
            self.test_ids = {e["id"] for e in events}
            self.mode = "Commissioning"
        await self.async_reconcile()
        self.coordinator.async_update_listeners()

    def stop(self):
        self.stopped = True
        if self.expiry_cancel:
            self.expiry_cancel()
            self.expiry_cancel = None
        self.watch_baseline = None
        self._cancel_timers()
        if hasattr(self, "remove_listener"):
            self.remove_listener()
