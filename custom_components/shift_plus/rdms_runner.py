"""Persistent RDMS scheduling with explicit, portable physical-output controls."""

from __future__ import annotations

import asyncio
import csv
import io
import logging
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

_LOGGER = logging.getLogger(__name__)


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
        self.watchdog = None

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
        from .rdms_watchdog import RdmsWatchdog

        self.watchdog = RdmsWatchdog(self.hass, self.entry_id, self)
        await self.watchdog.async_start()

        if self.mode == "Live" and self.options.get(
            "rdms_disconnected_test_authorized"
        ):
            try:
                until = datetime.fromisoformat(self.options["rdms_test_until"])
                if until.tzinfo is None or until <= dt_util.utcnow():
                    await self._async_test_expired(None)
                    return
            except (KeyError, ValueError, TypeError):
                await self._async_test_expired(None)
                return
            self.expiry_cancel = async_track_point_in_utc_time(
                self.hass, self._async_test_expired, until
            )
        # Temporary sync/readiness failures must not erase the user's authorization.
        # Dispatch still checks readiness on every attempt.
        if self.mode == "Live" and not self._enabled():
            _LOGGER.warning(
                "RDMS armed but execution is blocked: %s", self.block_reason()
            )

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
            if self.watchdog:
                self.hass.async_create_task(self.watchdog.async_scan())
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

    def block_reason(self):
        if self.mode == "Disabled":
            return "Automatic bookings are disabled"
        if self.mode == "Live" and not execution_ready(self.options, self.coordinator):
            from .rdms_config import sync_fresh

            if not sync_fresh(self.coordinator.store, dt_util.utcnow()):
                return "Roster sync is stale, incomplete or has conflicts"
            return "Live authorization or roster verification is invalid"
        return None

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
                    now - timedelta(seconds=15)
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
                    self.mode == "Disabled"
                    or not current
                    or current["scheduled_at"] != event["scheduled_at"]
                    or now - datetime.fromisoformat(event["scheduled_at"])
                    > timedelta(seconds=5)
                ):
                    cancel()
                    del self.timers[key]
                elif datetime.fromisoformat(event["scheduled_at"]) <= now:
                    live_due.add(key)
            old_history = set(self.ledger.history)
            self.ledger.reconcile(by_id.values(), now, live_due=live_due)
            for key in set(self.ledger.history) - old_history:
                record = self.ledger.history[key]
                if record.get("status") == "missed" and self.mode == "Disabled":
                    record["reason"] = (
                        "Automatic bookings were disabled at the scheduled time"
                    )
                _LOGGER.warning(
                    "RDMS missed %s %s: %s",
                    record["kind"],
                    record["scheduled_at"],
                    record.get("reason", "Timer not dispatched"),
                )
            # Recover visibility for a current duty whose on time passed without
            # a recorded attempt. Never dispatch or replay the historical event.
            for row in self.coordinator.data.get("rdms_booking_days", []):
                for event in row.get("events", []):
                    if (
                        event["kind"] == "on"
                        and datetime.fromisoformat(event["scheduled_at"]) <= now
                        and event["id"] not in self.ledger.history
                        and event["id"] not in self.ledger.tasks
                        and event["id"] not in self.timers
                        and not self.ledger.matching_on(event)
                        and any(
                            e["kind"] == "off"
                            and self.ledger.duty_pair(e) == self.ledger.duty_pair(event)
                            and datetime.fromisoformat(e["scheduled_at"]) > now
                            for e in row.get("events", [])
                        )
                    ):
                        self.ledger.history[event["id"]] = {
                            **event,
                            "status": "missed",
                            "reason": "No book-on recorded before deadline; no replay",
                            "recorded_at": now.isoformat(),
                        }
                        _LOGGER.warning(
                            "RDMS book-on missing at %s; no replay",
                            event["scheduled_at"],
                        )
            # An off event cannot be sent without a confirmed matching on.
            for key, event in list(self.ledger.tasks.items()):
                if event["kind"] == "off" and not self.ledger.matching_on(event):
                    future_on = any(
                        e["kind"] == "on"
                        and self.ledger.duty_pair(e) == self.ledger.duty_pair(event)
                        for e in self.ledger.tasks.values()
                    )
                    if not future_on:
                        self.ledger.record_skip(
                            key, "skipped", "No confirmed matching book-on", now
                        )
            if self.mode == "Disabled":
                self._cancel_timers()
                await self.store.async_save(self.ledger.snapshot())
                return
            for key, event in self.ledger.tasks.items():
                when = datetime.fromisoformat(event["scheduled_at"])
                if key not in self.timers and when > dt_util.utcnow():
                    cancel = async_track_point_in_utc_time(
                        self.hass, self._callback(key), when
                    )
                    self.timers[key] = (event, cancel)
                    event["registered_at"] = dt_util.utcnow().isoformat()
                    _LOGGER.debug("RDMS timer registered: %s %s", event["kind"], when)
            await self.store.async_save(self.ledger.snapshot())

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
                pending = self.ledger.tasks.get(key)
                if not pending:
                    return
                now = dt_util.utcnow()
                when = datetime.fromisoformat(pending["scheduled_at"])
                if now < when:
                    # Timer callbacks can arrive slightly early.
                    cancel = async_track_point_in_utc_time(
                        self.hass, self._callback(key), when
                    )
                    self.timers[key] = (pending, cancel)
                    return
                reason = None
                status = "blocked"
                if self.stopped or not self._enabled():
                    reason = (
                        "Automatic bookings are disabled or authorization is not ready"
                    )
                elif not self.coordinator.last_update_success:
                    reason = "Home Assistant roster refresh failed"
                elif not booking_is_current(self.coordinator, pending, now):
                    status, reason = (
                        "skipped",
                        "Booking changed or is no longer current",
                    )
                elif pending["kind"] == "off" and not self.ledger.matching_on(pending):
                    status, reason = "skipped", "No confirmed matching book-on"
                elif now - when > timedelta(seconds=5):
                    status, reason = (
                        "missed",
                        "Timer arrived after the execution window",
                    )
                if reason:
                    self.ledger.record_skip(key, status, reason, now)
                    _LOGGER.warning("RDMS %s %s: %s", pending["kind"], when, reason)
                    await self.store.async_save(self.ledger.snapshot())
                    self.coordinator.async_update_listeners()
                    return
                event = self.ledger.claim(key, now, tolerance=timedelta(seconds=5))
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
                        observations["reason"] = (
                            "Relay configuration or authorization unavailable"
                        )
                    else:
                        switches, seconds = settings
                        try:
                            outcome = await async_book_pulse(
                                self.hass,
                                switches[event["kind"]],
                                seconds,
                                observations,
                            )
                        except Exception as error:
                            outcome = "uncertain"
                            observations["reason"] = (
                                f"Relay service failed: {type(error).__name__}: {error}"
                            )
                self.ledger.history[key].update(observations)
                if self.mode == "Commissioning":
                    self.ledger.history[key]["commissioning"] = True
                if self.mode == "Live" and test_ready(self.options, self.coordinator):
                    self.ledger.history[key]["authorized_test"] = True
                if outcome == "uncertain" and "reason" not in observations:
                    self.ledger.history[key]["reason"] = (
                        "Relay state transition could not be confirmed"
                    )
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
        if self.watchdog:
            self.watchdog.stop()
        if self.expiry_cancel:
            self.expiry_cancel()
            self.expiry_cancel = None
        self.watch_baseline = None
        self._cancel_timers()
        if hasattr(self, "remove_listener"):
            self.remove_listener()
