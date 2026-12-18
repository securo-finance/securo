from celery import Celery

from app.core.config import get_settings
from app.core.feature_flags import feature_flag
from app.services import notification_channels

settings = get_settings()

celery_app = Celery(
    "securo",
    broker=settings.redis_url,
    backend=settings.redis_url,
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
)

celery_app.conf.beat_schedule = {
    "sync-all-connections-hourly": {
        "task": "app.tasks.sync_tasks.sync_all_connections",
        "schedule": 60 * 60,  # hourly; task applies BANK_SYNC_MIN_INTERVAL_HOURS
    },
    "generate-recurring-daily": {
        "task": "app.tasks.recurring_tasks.generate_all_recurring",
        "schedule": 60 * 60,  # every hour; generate_pending is idempotent (advances next_occurrence)
    },
    "run-deferred-recurring-detection-hourly": {
        "task": "app.tasks.recurring_tasks.run_deferred_recurring_detection",
        # Accounts a debounced sync left; queues a run only where some wait (ADR 0077).
        "schedule": 60 * 60,
    },
    "generate-recurring-invoices-daily": {
        "task": "app.tasks.invoice_schedule_tasks.generate_recurring_invoices",
        # Hourly, like recurring transactions: a period is emitted the
        # first run after its date, and the cursor plus the unique
        # (schedule, sequence) make every later run a no-op.
        "schedule": 60 * 60,
    },
    "apply-asset-growth-daily": {
        "task": "app.tasks.asset_tasks.apply_asset_growth_rules",
        "schedule": 60 * 60,  # every hour; idempotent (checks last value date)
    },
    "refresh-market-prices-daily": {
        "task": "app.tasks.asset_tasks.refresh_market_prices",
        # Once a day is enough for personal portfolio tracking — keeps us
        # well under Yahoo's unofficial per-IP caps and avoids the bot
        # heuristics that trip on a chatty schedule. Task upserts today's
        # AssetValue so history stays at one row per day per asset.
        "schedule": 60 * 60 * 24,
    },
    "sync-fx-rates-daily": {
        "task": "app.tasks.fx_rate_tasks.sync_fx_rates",
        "schedule": 60 * 60 * 12,  # twice daily (~60 API calls/month)
    },
    "restamp-recurring-fx-daily": {
        "task": "app.tasks.fx_rate_tasks.restamp_recurring_fx",
        "schedule": 60 * 60 * 12,  # twice daily, after FX rate sync
    },
    "restamp-fallback-fx-daily": {
        "task": "app.tasks.fx_rate_tasks.restamp_fallback_fx",
        # Twice daily, after FX rate sync — heals transactions that were
        # stamped with the 1:1 fallback (or left NULL) once real rates land.
        "schedule": 60 * 60 * 12,
    },
    "run-scheduled-backups-hourly": {
        "task": "app.tasks.backup_tasks.run_scheduled_backups",
        "schedule": 60 * 60,
    },
    "evaluate-notifications-hourly": {
        "task": "app.tasks.notification_tasks.evaluate_notifications",
        "schedule": 60 * 60,  # idempotent: rows follow what is stored
    },
    # Also sent at startup; hourly covers a start whose message reached a
    # worker still on the previous version. Once applied, one Redis read.
    "refresh-installed-rule-packs-hourly": {
        "task": "app.tasks.rule_pack_tasks.refresh_installed_rule_packs",
        "schedule": 60 * 60,
    },
}

if not settings.bank_sync_automatic_enabled:
    del celery_app.conf.beat_schedule["sync-all-connections-hourly"]

if not settings.maintenance_automatic_enabled:
    # Manual maintenance (ADR 0097): none of the periodic jobs are
    # scheduled. Their tasks stay registered, so a page button or an
    # operator dispatch (`app.lite_maintenance <job>`) still runs them;
    # the plugin and agent sweeps below keep their own switches.
    for key in (
        "generate-recurring-daily",
        "run-deferred-recurring-detection-hourly",
        "generate-recurring-invoices-daily",
        "apply-asset-growth-daily",
        "refresh-market-prices-daily",
        "sync-fx-rates-daily",
        "restamp-recurring-fx-daily",
        "restamp-fallback-fx-daily",
        "run-scheduled-backups-hourly",
        "evaluate-notifications-hourly",
        "refresh-installed-rule-packs-hourly",
    ):
        celery_app.conf.beat_schedule.pop(key, None)

if settings.maintenance_automatic_enabled and notification_channels.external():
    # Only scheduled with a channel outside the app set up.
    celery_app.conf.beat_schedule["deliver-notifications"] = {
        "task": "app.tasks.notification_tasks.deliver_notifications",
        "schedule": 60,
    }

if feature_flag("PLUGINS_ENABLED"):
    # Only scheduled when plugins are on, so an instance without them runs
    # nothing extra. Each connection keeps its own interval (at least 15
    # minutes, from the plugin's manifest); this only checks which are due.
    celery_app.conf.beat_schedule["sync-plugin-connections"] = {
        "task": "app.tasks.plugin_tasks.sync_plugin_connections",
        "schedule": 60 * 5,
    }

if feature_flag("AGENTS_ENABLED"):
    # Routines (ADR 0070): only with agents on. Checks every minute which are
    # due; each run is its own task.
    celery_app.conf.beat_schedule["fire-agent-routines"] = {
        "task": "app.agents.tasks.routines.fire_due_routines",
        "schedule": 60,
    }
    # Category fallback (ADR 0076): workspaces that picked an agent for what
    # the rules leave uncategorized. Each workspace runs in its own task, which
    # calls the model only when a new transaction is waiting.
    celery_app.conf.beat_schedule["category-fallback-sweep"] = {
        "task": "app.tasks.category_fallback_tasks.sweep",
        "schedule": 60,
    }

celery_app.conf.include = [
    "app.tasks.sync_tasks",
    "app.tasks.recurring_tasks",
    "app.tasks.invoice_schedule_tasks",
    "app.tasks.asset_tasks",
    "app.tasks.fx_rate_tasks",
    "app.tasks.backup_tasks",
    "app.tasks.notification_tasks",
    "app.tasks.plugin_tasks",
    # Dispatched once at startup (ADR 0079).
    "app.tasks.rule_pack_tasks",
    # Dispatched only by the document routes (DOCUMENT_AI_ENABLED).
    "app.tasks.document_tasks",
    # Scheduled and dispatched only with AGENTS_ENABLED (ADR 0076).
    "app.tasks.category_fallback_tasks",
    # Optional agents module — registering the import is harmless when
    # AGENTS_ENABLED=false (the task just won't be dispatched).
    "app.agents.tasks.ingest",
    "app.agents.tasks.routines",
    # Queued after a first sync or an import, only with AGENTS_ENABLED (ADR 0078).
    "app.agents.tasks.first_look",
]
