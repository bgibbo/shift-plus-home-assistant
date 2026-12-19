# RDMS installation and operation

RDMS is optional. The standard Shift + dashboard remains available. To use RDMS, install or upgrade Shift Plus from this repository, restart Home Assistant, then add the supplied `lovelace/shift-plus-rdms-dashboard.yaml` as a YAML dashboard. Change the example sensor IDs in the card to match your installation. The integration registers the card resource automatically in storage mode. For YAML resources, use the URL in the supplied dashboard and update its version when upgrading.

## Configure

Open Settings → Devices & services → Shift + → Configure. Select two **different** compatible switch entities and set the pulse duration (default two seconds). Configure an optional notification service for an existing CSV audit destination. Do not select unrelated switches. New installations start Disabled with no switches configured. Upgrades retain existing integration data and history. The old simulation option migrates to Simulation; it never grants physical permission.

The roster card has one RDMS Automatic Bookings switch. OFF cancels physical
execution while retaining the schedule. ON persists until deliberately switched
OFF. Production requires configured distinct relay switches and a valid locally
stored roster. There is no sync-age, verification-date or roster-digest expiry.
Configure a mobile notification service for failure alerts. Switching ON does
not itself issue a pulse.

## Verify and operate

The upcoming display covers 28 days. The execution scheduler maintains a rolling
60-day horizon from the stored recurring roster, refreshed at local midnight and
on data changes. App snapshots are used while they match stored records. Beyond
the snapshot, or when it no longer matches, the local recurring roster, overtime
and leave provide the calculation. Date-specific amendments absent from local
data cannot be inferred. Synchronisation updates the stored data when available;
an outage does not invalidate it.

On restart, future timers are rebuilt. A delayed or restarted task can execute
only within its calculated booking window. Expired tasks are recorded as missed.
A durable claim prevents repeat pulses after an uncertain outcome. Book-on and
book-off are independent. Hardware should provide its own safe auto-off because
Home Assistant cannot release a relay during a host or network outage.

## Architecture and recovery

Files live in `custom_components/shift_plus/`. `coordinator.py` selects valid
received schedules or expands the stored roster. `roster/booking_schedule.py`
and `roster/calculations.py` calculate booking windows. `rdms_runner.py` uses
Home Assistant point-in-time callbacks and sends switch pulses;
`roster/booking_ledger.py` persists claims and prevents duplicates.
`rdms_watchdog.py` independently checks deadlines and sends persistent and
mobile failure notifications after a 15-second grace period. Mobile service
acceptance does not confirm handset delivery. A crash after a claim is recorded
as uncertain and is never retried automatically. `rdms_observer.py` observes
switch transitions. `frontend.py` and the roster card present history and controls.

Back up the full Home Assistant configuration, including `.storage` and any external CSV audit file. The integration stores synchronized data in `shift_plus.storage.<entry_id>`, production and simulation ledgers in `shift_plus_rdms.<entry_id>` and its `.simulation` suffix, and observations in `shift_plus_rdms_observed.<entry_id>`. These are Home Assistant storage keys, not files to edit while running. The history endpoint also reads the existing `/config/RDMS_Log.csv` when present. GitHub contains software and example dashboards only.

On a replacement server, install the integration, restore the Home Assistant backup and audit file, restart with booking mode Disabled, configure the local switches again, install the dashboard, pair/sync the app and verify the roster. Recheck both outputs and perform a disconnected controlled test before authorizing Live. Do not restore an already-enabled mode without checking the receiving device and roster. Expired tasks are never dispatched on startup. Tasks inside their booking window can recover once.
