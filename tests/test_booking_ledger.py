from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.shift_plus.roster.booking_ledger import BookingLedger

NOW = datetime(2026, 12, 16, 23, 59, tzinfo=ZoneInfo("Europe/Dublin"))


def event(key="a", when=NOW + timedelta(minutes=2)):
    return {
        "id": key,
        "kind": "off",
        "duty_date": "2026-12-16",
        "scheduled_at": when.isoformat(),
    }


def test_edit_cancel_and_restart():
    ledger = BookingLedger()
    ledger.reconcile([event()], NOW)
    ledger = BookingLedger(ledger.snapshot())
    ledger.reconcile([event("replacement")], NOW)
    assert set(ledger.tasks) == {"replacement"}
    assert ledger.claim("a", NOW + timedelta(minutes=2)) is None
    ledger.reconcile([], NOW)
    assert not ledger.tasks


def test_claim_once_across_restart_and_midnight():
    ledger = BookingLedger()
    ledger.reconcile([event()], NOW)
    due = NOW + timedelta(minutes=2)
    assert ledger.claim("a", due)["duty_date"] == "2026-12-16"
    restored = BookingLedger(ledger.snapshot())
    restored.recover()
    assert restored.history["a"]["status"] == "uncertain"
    restored.reconcile([event()], due + timedelta(seconds=1))
    assert restored.claim("a", due) is None


def test_bounded_recovery_after_restart_and_no_expired_replay():
    due = NOW + timedelta(minutes=2)
    item = {**event(), "execute_until": (due + timedelta(minutes=4)).isoformat()}
    ledger = BookingLedger()
    ledger.reconcile([item], NOW)
    restored = BookingLedger(ledger.snapshot())
    restored.reconcile([item], due + timedelta(minutes=1))
    assert restored.claim("a", due + timedelta(minutes=1), startup=True)
    expired = BookingLedger(ledger.snapshot())
    expired.reconcile([item], due + timedelta(minutes=5))
    assert not expired.tasks
    assert expired.history["a"]["status"] == "missed"


def test_early_callback_and_simulated_execution():
    ledger = BookingLedger()
    ledger.reconcile([event()], NOW)
    assert ledger.claim("a", NOW) is None
    assert "a" in ledger.tasks
    assert ledger.claim("a", NOW + timedelta(minutes=2))
    ledger.finish("a", "simulated", NOW + timedelta(minutes=2))
    assert ledger.history["a"]["status"] == "simulated"


def test_edit_after_activation_cannot_repeat_same_duty_action():
    ledger = BookingLedger()
    ledger.reconcile([event()], NOW)
    due = NOW + timedelta(minutes=2)
    assert ledger.claim("a", due)
    ledger.finish("a", "relay_activated", due)
    ledger.reconcile([event("edited", due + timedelta(hours=1))], due)
    assert not ledger.tasks


def test_restart_records_missed_without_replay():
    ledger = BookingLedger()
    ledger.reconcile([event()], NOW)
    restored = BookingLedger(ledger.snapshot())
    restored.reconcile([event()], NOW + timedelta(minutes=3))
    assert not restored.tasks
    assert restored.history["a"]["status"] == "missed"


def test_rest_period_edit_cannot_replay_a_claimed_boundary():
    from datetime import UTC, datetime, timedelta

    now = datetime(2030, 1, 1, 8, tzinfo=UTC)
    first = {
        "id": "old",
        "booking_key": "rest|ot:a|on",
        "overtime_ids": ["a"],
        "duty_date": "2030-01-01",
        "kind": "on",
        "scheduled_at": now.isoformat(),
    }
    ledger = BookingLedger()
    ledger.tasks["old"] = first
    assert ledger.claim("old", now)
    ledger.finish("old", "relay_activated", now)
    edited = {
        **first,
        "id": "edited",
        "overtime_ids": ["a", "b"],
        "scheduled_at": (now + timedelta(minutes=5)).isoformat(),
    }
    independent = {
        **first,
        "id": "second",
        "booking_key": "rest|ot:c|on",
        "overtime_ids": ["c"],
        "scheduled_at": (now + timedelta(hours=2)).isoformat(),
    }
    ledger.reconcile([edited, independent], now)
    assert set(ledger.tasks) == {"second"}
