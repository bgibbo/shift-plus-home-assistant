"""Validate the app's self-contained booking snapshot without recalculating it."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo


def received_schedule(payload, *, roster_id, unit_id, now):
    """Return display rows and future tasks. Invalid snapshots fail closed."""
    if not isinstance(payload, dict) or payload.get("schema") != 1:
        raise ValueError("Missing or unsupported app booking schedule")
    if payload.get("timezone") != "Europe/Dublin":
        raise ValueError("Unexpected booking timezone")
    if payload.get("roster_id") != roster_id or payload.get("unit_id") != unit_id:
        raise ValueError("Booking schedule does not match active roster")
    rows = payload.get("days")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 40:
        raise ValueError("Invalid booking date range")
    zone = ZoneInfo("Europe/Dublin")
    today = now.astimezone(zone).date()
    dates, ids, events, display = set(), set(), [], []
    for row in rows:
        day = date.fromisoformat(row["date"])
        if day in dates or not today - timedelta(days=40) <= day <= today + timedelta(
            days=39
        ):
            raise ValueError("Invalid or stale booking date")
        dates.add(day)
        kinds = set()
        for event in row["events"]:
            key, kind = event["id"], event["kind"]
            when = datetime.fromisoformat(event["scheduled_at"])
            if (
                not isinstance(key, str)
                or not key
                or key in ids
                or kind not in {"on", "off"}
                or kind in kinds
                or event["duty_date"] != day.isoformat()
                or when.tzinfo is None
                or when.astimezone(zone).date()
                not in {day, day + timedelta(days=1), day - timedelta(days=1)}
            ):
                raise ValueError("Invalid booking event")
            ids.add(key)
            kinds.add(kind)
            if when > now and day >= today - timedelta(days=1):
                events.append(dict(event))
        if today <= day < today + timedelta(days=28):
            display.append(dict(row))
    if today not in dates:
        raise ValueError("Booking schedule does not cover today")
    return sorted(display, key=lambda r: r["date"]), sorted(
        events, key=lambda e: datetime.fromisoformat(e["scheduled_at"])
    )


def source_matches(payload, *, overtime, leave, roster_settings):
    """Reject a schedule left behind by a partial or older-client sync."""
    source = payload.get("source")
    if not isinstance(source, dict):
        return False

    def project(records, fields):
        return sorted(
            ({key: item.get(key) for key in fields} for item in records),
            key=lambda item: str(item.get("id", "")),
        )

    return (
        source.get("roster_schedule_settings") == roster_settings
        and source.get("overtime")
        == project(overtime, ("id", "date", "start_minutes", "finish_minutes"))
        and source.get("annual_leave")
        == project(leave, ("id", "start_date", "number_of_days", "day_portion"))
    )
