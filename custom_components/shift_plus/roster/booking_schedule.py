"""Calculate stable RDMS booking times from Shift Plus duty boundaries."""

from __future__ import annotations

from datetime import date, datetime, timedelta, tzinfo
from hashlib import sha256

from .calculations import leave_for_date, overtime_for_date, work_boundaries
from .engine import Duty


def _offset(identity: str) -> int:
    return int.from_bytes(sha256(identity.encode()).digest()[:4], "big") % 14


def booking_events(
    duty: Duty,
    *,
    overtime: dict | None,
    leave: dict | None,
    time_zone: tzinfo,
    include_briefing: bool = True,
) -> list[dict[str, str]]:
    """Return events for one originating duty date, independent of phone settings."""
    bounds = work_boundaries(
        duty,
        overtime=overtime,
        leave_portion=leave.get("day_portion") if leave else None,
        include_briefing=include_briefing and duty.working,
        time_zone=time_zone,
    )
    result = []
    for kind, boundary in (
        ("on", bounds.effective_start),
        ("off", bounds.effective_end),
    ):
        if boundary is None:
            continue
        if kind == "on" and bounds.booking_on_opens is None:
            continue
        if kind == "off" and bounds.booking_off_opens is None:
            continue
        identity = (
            f"{duty.roster_id}|{duty.unit_id}|{duty.date}|{kind}|{boundary.isoformat()}"
        )
        offset = _offset(identity)
        when = (
            boundary - timedelta(minutes=14 - offset)
            if kind == "on"
            else boundary + timedelta(minutes=1 + offset)
        )
        result.append(
            {
                "id": sha256(identity.encode()).hexdigest(),
                "duty_date": duty.date.isoformat(),
                "kind": kind,
                "scheduled_at": when.isoformat(),
                # Bound recovery to the same range used to select booking times.
                "execute_until": (
                    boundary - timedelta(microseconds=1)
                    if kind == "on"
                    else boundary + timedelta(minutes=15, microseconds=-1)
                ).isoformat(),
            }
        )
    return result


def rest_overtime_events(duty, records, *, leave, time_zone, include_briefing=True):
    """Combine overlapping rest-day overtime, keeping separate periods distinct."""
    periods = []
    for record in sorted(records, key=lambda r: int(r["start_minutes"])):
        start = int(record["start_minutes"])
        end = int(record["finish_minutes"])
        if end <= start:
            end += 1440
        if periods and start <= periods[-1][1]:
            periods[-1][1] = max(periods[-1][1], end)
            periods[-1][2].append(record["id"])
        else:
            periods.append([start, end, [record["id"]]])
    result = []
    for start, end, ids in periods:
        ot = {"start_minutes": start, "finish_minutes": end % 1440}
        for event in booking_events(
            duty,
            overtime=ot,
            leave=leave,
            time_zone=time_zone,
            include_briefing=include_briefing,
        ):
            result.append(
                {
                    **event,
                    "duty_code": duty.code,
                    "overtime": ot,
                    "overtime_ids": sorted(ids),
                    "booking_key": f"{duty.roster_id}|{duty.unit_id}|{duty.date}|"
                    f"ot:{min(ids)}|{event['kind']}",
                }
            )
    return result


def booking_schedule(
    engine,
    *,
    start: date,
    days: int,
    roster_id: str,
    unit_id: str,
    overtime: list[dict],
    leave: list[dict],
    time_zone: tzinfo,
    include_briefing: bool = True,
    configure_duty=None,
) -> list[dict[str, str]]:
    """Build a bounded schedule from synchronized Shift Plus records."""
    if not 1 <= days <= 370:
        raise ValueError("days must be between 1 and 370")
    events = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        duty = engine.duty(day, roster_id, unit_id)
        if configure_duty:
            duty = configure_duty(duty)
        daily_ot = [item for item in overtime if item["date"] == day.isoformat()]
        if not duty.working and daily_ot:
            events.extend(
                rest_overtime_events(
                    duty,
                    daily_ot,
                    leave=leave_for_date(leave, day),
                    time_zone=time_zone,
                    include_briefing=include_briefing,
                )
            )
            continue
        events.extend(
            booking_events(
                duty,
                overtime=overtime_for_date(overtime, day),
                leave=leave_for_date(leave, day),
                time_zone=time_zone,
                include_briefing=include_briefing,
            )
        )
    return sorted(
        events,
        key=lambda event: datetime.fromisoformat(event["scheduled_at"]).timestamp(),
    )
