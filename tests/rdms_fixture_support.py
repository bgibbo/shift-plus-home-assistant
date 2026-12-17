def source_operations(phone, snapshot):
    source = snapshot["source"]
    operations = [
        phone.local_change(
            "active_configuration",
            "active",
            {
                "active_roster_id": snapshot["roster_id"],
                "active_unit_id": snapshot["unit_id"],
                "roster_schedule_settings": source["roster_schedule_settings"],
            },
        )
    ]
    for kind in ("overtime", "annual_leave"):
        desired = {r["id"]: r for r in source[kind]}
        for _key, record in list(phone.records.items()):
            if (
                record.record_type == kind
                and record.record_id not in desired
                and not record.tombstone
            ):
                operations.append(
                    phone.local_change(kind, record.record_id, None, tombstone=True)
                )
        for key, row in desired.items():
            operations.append(
                phone.local_change(
                    kind, key, {k: v for k, v in row.items() if k != "id"}
                )
            )
    return operations
