from custom_components.shift_plus.rdms_history import duty_history, read_duty_csv


def test_history_groups_and_deduplicates_without_claiming_unconfirmed(tmp_path):
    path = tmp_path / "log.csv"
    path.write_text(
        "2026-12-18T04:20:00+00:00,RDMS_PLAN,Day 1,Early,"
        "LogOn 2026-12-18 06:35:00,LogOff 2026-12-18 17:09:00\n"
        "2026-12-18T06:35:02+00:00,RDMS_AUDIT_LOG_ON,RosterDay 1,AnnualLeave off,"
        "PlannedLogOn 2026-12-18 06:35:00,PlannedLogOff 2026-12-18 17:09:00,"
        "Pulse sent to Output 6\n"
        "2026-12-18T17:09:02+00:00,RDMS_AUDIT_LOG_OFF,RosterDay 1,AnnualLeave off,"
        "PlannedLogOn 2026-12-18 06:35:00,PlannedLogOff 2026-12-18 17:09:00,"
        "Pulse sent to Output 5\n"
    )
    csv, plans = read_duty_csv(path, "Europe/Dublin")
    rows = duty_history(
        csv,
        plans,
        [
            {
                "id": "on",
                "duty_date": "2026-12-18",
                "duty_code": "E",
                "kind": "on",
                "scheduled_at": "2026-12-18T06:35:00+00:00",
                "relay_on_at": "2026-12-18T06:35:00.017000+00:00",
                "status": "relay_activated",
            }
        ],
        "Europe/Dublin",
    )
    assert len(rows) == 1
    assert rows[0]["on"]["confirmed"]
    # A legacy CSV pulse is not physical confirmation.
    assert not rows[0]["off"]["confirmed"]


def test_failure_overtime_and_commissioning_are_distinct():
    common = {
        "duty_date": "2026-12-19",
        "duty_code": "R",
        "overtime": {"start_minutes": 600},
        "booking_key": "roster|unit|2026-12-19|ot:123|on",
        "kind": "on",
        "scheduled_at": "2026-12-19T10:00:00+00:00",
        "status": "missed",
    }
    rows = duty_history(
        [],
        {},
        [common, {**common, "id": "commissioning-test", "commissioning": True}],
        "Europe/Dublin",
    )
    assert len(rows) == 1 and rows[0]["overtime"]
    assert rows[0]["on"]["failed"] and not rows[0]["on"]["confirmed"]


def test_confirmed_event_wins_over_obsolete_failed_attempt():
    base = {
        "duty_date": "2026-12-19",
        "duty_code": "R",
        "overtime": {"start_minutes": 600},
        "booking_key": "roster|unit|2026-12-19|ot:123|on",
        "kind": "on",
        "scheduled_at": "2026-12-19T10:00:00+00:00",
    }
    rows = duty_history(
        [],
        {},
        [
            {**base, "status": "missed"},
            {
                **base,
                "status": "relay_activated",
                "relay_on_at": "2026-12-19T10:01:00+00:00",
            },
        ],
        "Europe/Dublin",
    )
    assert rows[0]["on"]["confirmed"]
    assert not rows[0]["on"]["failed"]
