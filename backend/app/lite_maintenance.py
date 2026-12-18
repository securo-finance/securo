"""Publish the Lite profile's maintenance tasks from a host timer or by hand.

The cadences (`hourly`, `daily`) are the automatic path: while
`MAINTENANCE_AUTOMATIC_ENABLED` is false they publish nothing (ADR 0097).
The single-job cadences (`recurring`, `detection`, `invoices`, `growth`,
`prices`, `notifications`, `rule-packs`, `fx`) are the manual path an
operator dispatches explicitly, and `backups` is the one retained
schedule: its twice-daily timer unit is opt-in on the host and publishes
regardless of the automatic switch, because a forgotten backup is the
one failure a manual profile should not risk.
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
_BACKUPS = (_BACKUP,)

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

# `fx` is deliberately not automatic-gated: dispatching it is always an
# explicit operator request (the FX timer unit is opt-in on the host),
# and its own scheduled-mode gate below decides whether rates are due.
_AUTOMATIC = frozenset({"hourly", "daily"})


def dispatch(cadence: str) -> None:
    keys, interval = _DISPATCHES[cadence]
    if cadence in _AUTOMATIC and not settings.maintenance_automatic_enabled:
        print("Automatic maintenance is disabled (MAINTENANCE_AUTOMATIC_ENABLED=false)")
        return
    if cadence == "fx" and settings.fx_sync_mode != "scheduled":
        print("Scheduled FX is disabled")
        return

    expires = datetime.now(timezone.utc) + interval
    tasks = list(keys)
    if cadence == "fx":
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
    dispatch(parser.parse_args().cadence)


if __name__ == "__main__":
    main()
