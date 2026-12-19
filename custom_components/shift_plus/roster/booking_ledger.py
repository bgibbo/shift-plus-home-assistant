"""Persistent-state model for booking tasks. No hardware access."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime


class BookingLedger:
    """Reconcile schedules and claim each event at most once."""

    def __init__(self, state=None):
        self.state = deepcopy(state or {})
        self.tasks = self.state.setdefault("tasks", {})
        self.history = self.state.setdefault("history", {})

    @staticmethod
    def in_window(event, now):
        """Recovery ends at the duty's bounded booking window."""
        when = datetime.fromisoformat(event["scheduled_at"])
        until = datetime.fromisoformat(
            event.get("execute_until", event["scheduled_at"])
        )
        return when <= now <= until

    def reconcile(self, events, now, *, live_due=(), recover_due=True):
        """Replace pending tasks without repeating a consumed physical attempt."""
        events = list(events)
        by_id = {e["id"]: e for e in events}
        live_due = set(live_due)
        # Reopen only the old, erroneous matching-on suppression. Keep the
        # original outcome as evidence; never reopen a physical/uncertain claim.
        for key, record in list(self.history.items()):
            current = by_id.get(key)
            if (
                current
                and record.get("kind") == "off"
                and record.get("status") == "skipped"
                and record.get("reason") == "No confirmed matching book-on"
                and datetime.fromisoformat(
                    current.get("execute_until", current["scheduled_at"])
                )
                >= now
                and recover_due
            ):
                self.state.setdefault("prior_attempts", []).append(deepcopy(record))
                del self.history[key]

        for key, event in list(self.tasks.items()):
            if (
                key in by_id
                and key not in self.history
                and datetime.fromisoformat(event["scheduled_at"]) <= now
                and key not in live_due
                and not (recover_due and self.in_window(by_id[key], now))
            ):
                self.history[key] = {
                    **event,
                    "status": "missed",
                    "reason": "Timer was not dispatched within the booking window",
                    "recorded_at": now.isoformat(),
                }
        consumed = {
            k: r
            for k, r in self.history.items()
            if r.get("status")
            in {"claimed", "uncertain", "relay_activated", "simulated"}
        }
        completed = {
            r.get("booking_key", (r["duty_date"], r["kind"])) for r in consumed.values()
        }
        legacy_completed = {
            (r["duty_date"], r["kind"])
            for r in consumed.values()
            if "booking_key" not in r
        }
        regular_completed = {
            (r["duty_date"], r["kind"])
            for r in consumed.values()
            if not r.get("overtime_ids")
        }
        completed_periods = [
            (r["duty_date"], r["kind"], set(r.get("overtime_ids", [])))
            for r in consumed.values()
            if r.get("overtime_ids")
        ]
        pending = {}
        for event in events:
            key = event["id"]
            when = datetime.fromisoformat(event["scheduled_at"])
            if (
                key not in self.history
                and (event["duty_date"], event["kind"]) not in legacy_completed
                and (
                    event.get("overtime_ids")
                    or (event["duty_date"], event["kind"]) not in regular_completed
                )
                and not any(
                    day == event["duty_date"]
                    and kind == event["kind"]
                    and ids.intersection(event.get("overtime_ids", []))
                    for day, kind, ids in completed_periods
                )
                and event.get("booking_key", (event["duty_date"], event["kind"]))
                not in completed
                and (
                    when > now
                    or key in live_due
                    or (recover_due and self.in_window(event, now))
                )
            ):
                pending[key] = dict(event)
                old = self.tasks.get(key, {})
                if old.get("scheduled_at") == event["scheduled_at"] and old.get(
                    "registered_at"
                ):
                    pending[key]["registered_at"] = old["registered_at"]
        self.tasks.clear()
        self.tasks.update(pending)

    def claim(self, key, now, *, startup=False, tolerance=None):
        """Persist a single claim before dispatch, including bounded recovery."""
        event = self.tasks.pop(key, None)
        if not event or key in self.history:
            return None
        when = datetime.fromisoformat(event["scheduled_at"])
        if now < when:
            self.tasks[key] = event
            return None
        valid = self.in_window(event, now)
        if tolerance is not None:
            valid = now - when <= tolerance
        status = "claimed" if valid else "missed"
        self.history[key] = {**event, "status": status, "recorded_at": now.isoformat()}
        if not valid:
            self.history[key]["reason"] = "Booking window expired before dispatch"
        return event if valid else None

    def record_skip(self, key, status, reason, now):
        """Record a terminal outcome without issuing a relay command."""
        event = self.tasks.pop(key, None)
        if event is not None and key not in self.history:
            self.history[key] = {
                **event,
                "status": status,
                "reason": reason,
                "recorded_at": now.isoformat(),
            }

    @staticmethod
    def duty_pair(item):
        key = item.get("booking_key")
        if key:
            return key.rsplit("|", 1)[0]
        return (item["duty_date"], tuple(item.get("overtime_ids", [])))

    def matching_on(self, event):
        """Require a confirmed on pulse for the same continuous duty."""
        return any(
            r.get("kind") == "on"
            and r.get("status") == "relay_activated"
            and self.duty_pair(r) == self.duty_pair(event)
            for r in self.history.values()
        )

    def finish(self, key, status, now):
        """Record relay command outcome without implying RDMS acceptance."""
        if status not in {"relay_activated", "failed", "uncertain", "simulated"}:
            raise ValueError("Invalid outcome")
        if self.history[key]["status"] != "claimed":
            raise ValueError("Task was not claimed")
        self.history[key].update(status=status, completed_at=now.isoformat())

    def recover(self):
        """A crash after a claim leaves the physical outcome unknown."""
        for record in self.history.values():
            if record["status"] == "claimed":
                record["status"] = "uncertain"
                record["reason"] = (
                    "Home Assistant restarted after the event was claimed"
                )

    def snapshot(self):
        return deepcopy(self.state)
