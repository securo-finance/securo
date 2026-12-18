"""Publish the Lite profile's maintenance tasks from a host timer or by hand.

Timer invocations pass `--automatic` (the systemd maintenance unit does):
while `MAINTENANCE_AUTOMATIC_ENABLED` is false they publish nothing
(ADR 0097). Without the flag the invocation is an operator's explicit
request and always publishes — that is the manual path, including `fx`
under scheduled FX and the single-job cadences (`recurring`,
`detection`, `invoices`, `growth`, `prices`, `notifications`,
`rule-packs`). `backups` is the one retained schedule: its twice-daily
timer unit publishes regardless of the switch and of `--automatic`,
because a forgotten backup is the one failure a manual profile should
not risk.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone

from celery import chain

from app.worker import celery_app, settings

# Task names, spelled out rather than read from the Beat schedule: with
# automatic maintenance off the schedule entries are gone (worker.py),
# and the manual path has to resolve the same names without them. Only
# the jobs listed here are eligible.
_RECURRING = "app.tasks.recurring_tasks.generate_all_recurring"
_DETECTION = "app.tasks.recurring_tasks.run_deferred_recurring_detection"
_INVOICES = "app.tasks.invoice_schedule_tasks.generate_recurring_invoices"
_GROWTH = "app.tasks.asset_tasks.apply_asset_growth_rules"
_PRICES = "app.tasks.asset_tasks.refresh_market_prices"
_BACKUP = "app.tasks.backup_tasks.run_scheduled_backups"
_NOTIFICATIONS = "app.tasks.notification_tasks.evaluate_notifications"
_RULE_PACKS = "app.tasks.rule_pack_tasks.refresh_installed_rule_packs"

_HOURLY = (_RECURRING, _DETECTION, _INVOICES, _GROWTH, _BACKUP, _NOTIFICATIONS, _RULE_PACKS)
_DAILY = (_PRICES,)
_FX = (
    "app.tasks.fx_rate_tasks.sync_fx_rates",
    "app.tasks.fx_rate_tasks.restamp_recurring_fx",
    "app.tasks.fx_rate_tasks.restamp_fallback_fx",
)
# The retained schedule runs the backup check and then evaluates
# notifications in the same dispatch: a failed archive records its
# failure timestamp, which the next successful archive clears — without
# an evaluation between the two, a manual-only profile could clear a
# failure no one ever saw.
_BACKUPS = (_BACKUP, _NOTIFICATIONS)

# The automatic cadences and the manual single jobs share one table; the
# gate below, not the table, tells an automatic publication from a manual
# one. Expiry matches the cadence, so a queued job a stopped worker never
# wakes for goes stale instead of piling up.
_DISPATCHES: dict[str, tuple[tuple[str, ...], timedelta]] = {
    "hourly": (_HOURLY, timedelta(hours=1)),
    "daily": (_DAILY, timedelta(days=1)),
    "fx": (_FX, timedelta(hours=12)),
    "backups": (_BACKUPS, timedelta(hours=12)),
    "recurring": ((_RECURRING,), timedelta(hours=1)),
    "detection": ((_DETECTION,), timedelta(hours=1)),
    "invoices": ((_INVOICES,), timedelta(hours=1)),
    "growth": ((_GROWTH,), timedelta(hours=1)),
    "prices": (_DAILY, timedelta(days=1)),
    "notifications": ((_NOTIFICATIONS,), timedelta(minutes=5)),
    "rule-packs": ((_RULE_PACKS,), timedelta(hours=1)),
}

# The cadences a host timer represents. `backups` is absent on purpose:
# it is the retained schedule and publishes even for timer invocations
# while automatic maintenance is off. `fx` is present so the FX *timer*
# respects the switch, while an explicit manual `fx` dispatch (no
# `--automatic`) still publishes under scheduled FX.
_AUTOMATIC = frozenset({"hourly", "daily", "fx"})


def dispatch(cadence: str, *, automatic: bool = False) -> None:
    keys, interval = _DISPATCHES[cadence]
    if automatic and cadence in _AUTOMATIC and not settings.maintenance_automatic_enabled:
        print("Automatic maintenance is disabled (MAINTENANCE_AUTOMATIC_ENABLED=false)")
        return
    if cadence == "fx" and settings.fx_sync_mode != "scheduled":
        print("Scheduled FX is disabled")
        return

    # The retained backup chain gets days, not one cadence, to be picked
    # up: a stopped worker that cannot wake must not let the recovery job
    # expire unseen in Redis. (Publisher success only means Redis accepted
    # the message; the journal and the Backups page's last-run time are
    # how an operator spots a longer gap.)
    expiry = timedelta(days=3) if cadence == "backups" else interval
    expires = datetime.now(timezone.utc) + expiry
    tasks = list(keys)
    if cadence in ("fx", "backups"):
        chain(celery_app.signature(task, immutable=True, expires=expires) for task in tasks).apply_async()
        print(f"Queued {', '.join(tasks)}")
        return

    with celery_app.producer_or_acquire() as producer:
        for task in tasks:
            celery_app.send_task(task, producer=producer, expires=expires)
            print(f"Queued {task}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cadence", choices=tuple(_DISPATCHES))
    parser.add_argument(
        "--automatic", action="store_true",
        help="invoked by a host timer: publish nothing while automatic maintenance is off",
    )
    args = parser.parse_args()
    dispatch(args.cadence, automatic=args.automatic)


if __name__ == "__main__":
    main()
