"""Read-only duty presentation for the RDMS audit history."""

from __future__ import annotations

import csv
from datetime import datetime
from zoneinfo import ZoneInfo


def _stamp(value, zone):
    try:
        dt = datetime.fromisoformat(str(value).strip())
        return dt.replace(tzinfo=zone) if dt.tzinfo is None else dt.astimezone(zone)
    except (ValueError, TypeError):
        return None


def _field(row, prefix):
    return next((v[len(prefix) :].strip() for v in row if v.startswith(prefix)), None)


def read_duty_csv(path, timezone):
    """Read historical plans and audit entries without changing the CSV."""
    zone = ZoneInfo(timezone)
    plans, records = {}, []
    try:
        with open(path, encoding="utf-8-sig", errors="replace", newline="") as stream:
            for row in csv.reader(stream):
                if len(row) < 3:
                    continue
                tag = row[1].strip()
                if tag == "RDMS_PLAN":
                    on = _stamp(_field(row, "LogOn "), zone)
                    off = _stamp(_field(row, "LogOff "), zone)
                    if on and off and len(row) > 3:
                        plans[(on.isoformat(), off.isoformat())] = row[3].strip()
                    continue
                if tag not in ("RDMS_AUDIT_LOG_ON", "RDMS_AUDIT_LOG_OFF"):
                    continue
                result = " ".join(row[6:])
                lower = result.lower()
                if any(
                    word in lower
                    for word in ("simulat", "commissioning test", "no real pulse")
                ):
                    continue
                at = _stamp(row[0], zone)
                if not at:
                    continue
                on = _stamp(_field(row, "PlannedLogOn "), zone)
                off = _stamp(_field(row, "PlannedLogOff "), zone)
                scheduled = _stamp(_field(row, "Scheduled "), zone)
                kind = "on" if tag.endswith("_ON") else "off"
                if not scheduled:
                    scheduled = on if kind == "on" else off
                if not scheduled:
                    continue
                day_field = _field(row, "DutyDate ")
                duty_date = day_field or (on or scheduled).date().isoformat()
                failed = any(
                    word in lower
                    for word in ("failed", "missed", "blocked", "skipped", "uncertain")
                )
                confirmed = "outcome relay_activated" in lower
                records.append(
                    {
                        "duty_date": duty_date,
                        "kind": kind,
                        "scheduled_at": scheduled.isoformat(),
                        "at": (scheduled if failed else at).isoformat(),
                        "confirmed": confirmed and not failed,
                        "failed": failed,
                        "plan": (on.isoformat(), off.isoformat())
                        if on and off
                        else None,
                        "event_id": _field(row, "Event "),
                    }
                )
    except OSError:
        return [], {}
    return records, plans


def duty_history(csv_data, plans, records, timezone):
    """Merge ledger and CSV into one row per duty without inventing confirmations."""
    zone = ZoneInfo(timezone)
    rows, seen, by_schedule = {}, set(), {}
    names = {"Early": "E", "Late": "L", "Night": "N", "Rest": "R"}

    def add(key, day, code, overtime, kind, value):
        row = rows.setdefault(
            key, {"date": day, "code": code, "overtime": bool(overtime)}
        )
        previous = row.get(kind)
        if previous is None or (value["confirmed"] and not previous["confirmed"]):
            row[kind] = value

    for r in records:
        if r.get("commissioning") or str(r.get("id", "")).startswith("commissioning-"):
            continue
        status = r.get("status")
        if status not in {
            "relay_activated",
            "failed",
            "missed",
            "blocked",
            "skipped",
            "uncertain",
        }:
            continue
        when = _stamp(r.get("scheduled_at"), zone)
        if not when or r.get("kind") not in ("on", "off"):
            continue
        day = r.get("duty_date") or when.date().isoformat()
        pair = r.get("booking_key", "").rsplit("|", 1)[0]
        if not pair:
            pair = (day, tuple(r.get("overtime_ids") or ()))
        kind = r["kind"]
        actual = (
            _stamp(r.get("relay_on_at"), zone) if status == "relay_activated" else None
        )
        add(
            pair,
            day,
            r.get("duty_code") or "",
            r.get("overtime") or r.get("overtime_ids"),
            kind,
            {
                "time": (actual or when).isoformat(),
                "confirmed": bool(actual),
                "failed": status != "relay_activated",
            },
        )
        seen.add(r.get("id"))
        by_schedule[(kind, when.isoformat())] = pair

    for r in reversed(csv_data):
        when = _stamp(r["scheduled_at"], zone)
        if not when or r.get("event_id") in seen:
            continue
        pair = by_schedule.get((r["kind"], when.isoformat()))
        if pair is not None:
            continue
        plan = r.get("plan")
        pair = next(
            (
                by_schedule[(kind, stamp)]
                for kind, stamp in zip(("on", "off"), plan or (), strict=False)
                if (kind, stamp) in by_schedule
            ),
            ("csv", plan or (r["duty_date"],)),
        )
        code = names.get(plans.get(plan), plans.get(plan, "")) if plan else ""
        add(
            pair,
            r["duty_date"],
            code,
            False,
            r["kind"],
            {
                "time": r["at"],
                "confirmed": r["confirmed"],
                "failed": r["failed"],
            },
        )
    return sorted(
        rows.values(),
        key=lambda r: (
            r["date"],
            max((r.get(k, {}).get("time", "") for k in ("on", "off")), default=""),
        ),
        reverse=True,
    )[:500]
