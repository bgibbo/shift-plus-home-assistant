"""Persistent-state model for booking tasks. No hardware access."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta


class BookingLedger:
    """Reconcile schedules and claim each event at most once."""

    def __init__(self, state=None):
        self.state = deepcopy(state or {})
        self.tasks = self.state.setdefault("tasks", {})
        self.history = self.state.setdefault("history", {})

    def reconcile(self, events, now, *, live_due=()):
        """Replace pending tasks, retaining all execution history."""
        pending = {}
        live_due = set(live_due)
        for key, event in list(self.tasks.items()):
            if (
                datetime.fromisoformat(event["scheduled_at"]) <= now
                and key not in self.history
                and key not in live_due
            ):
                self.history[key] = {
                    **event,
                    "status": "missed",
                    "reason": "Scheduled timer was not dispatched before its deadline",
                    "recorded_at": now.isoformat(),
                }
        # A missed or blocked attempt must not suppress a later, edited booking.
        # A claimed or uncertain physical attempt must never be repeated.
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
        completed_periods = [
            (r["duty_date"], r["kind"], set(r.get("overtime_ids", [])))
            for r in consumed.values()
            if r.get("overtime_ids")
        ]
        for event in events:
            key = event["id"]
            when = datetime.fromisoformat(event["scheduled_at"])
            if (
                key not in self.history
                and (event["duty_date"], event["kind"]) not in legacy_completed
                and not any(
                    day == event["duty_date"]
                    and kind == event["kind"]
                    and ids.intersection(event.get("overtime_ids", []))
                    for day, kind, ids in completed_periods
                )
                and event.get("booking_key", (event["duty_date"], event["kind"]))
                not in completed
                and (when > now or key in live_due)
            ):
                pending[key] = dict(event)
                old = self.tasks.get(key, {})
                if old.get("scheduled_at") == event["scheduled_at"] and old.get(
                    "registered_at"
                ):
                    pending[key]["registered_at"] = old["registered_at"]
        self.tasks.clear()
        self.tasks.update(pending)

    def claim(self, key, now, *, startup=False, tolerance=timedelta(seconds=2)):
        """Claim a current task before dispatch. Never catch up after startup."""
        event = self.tasks.pop(key, None)
        if not event or key in self.history:
            return None
        when = datetime.fromisoformat(event["scheduled_at"])
        if now < when:
            self.tasks[key] = event
            return None
        status = "missed" if startup or now - when > tolerance else "claimed"
        self.history[key] = {**event, "status": status, "recorded_at": now.isoformat()}
        return event if status == "claimed" else None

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
        return deepcopy({"tasks": self.tasks, "history": self.history})
