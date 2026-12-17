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
                    "recorded_at": now.isoformat(),
                }
        completed = {
            r.get("booking_key", (r["duty_date"], r["kind"]))
            for r in self.history.values()
        }
        legacy_completed = {
            (r["duty_date"], r["kind"])
            for r in self.history.values()
            if "booking_key" not in r
        }
        completed_periods = [
            (r["duty_date"], r["kind"], set(r.get("overtime_ids", [])))
            for r in self.history.values()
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

    def snapshot(self):
        return deepcopy({"tasks": self.tasks, "history": self.history})
