from unittest.mock import Mock

from app import lite_maintenance


def test_hourly_dispatch_keeps_financial_maintenance_without_automatic_bank_sync(monkeypatch):
    send = Mock()
    monkeypatch.setattr(lite_maintenance.celery_app, "send_task", send)

    lite_maintenance.dispatch("hourly")

    assert [call.args[0].rsplit(".", 1)[1] for call in send.call_args_list] == [
        "generate_all_recurring",
        "run_deferred_recurring_detection",
        "generate_recurring_invoices",
        "apply_asset_growth_rules",
        "run_scheduled_backups",
        "evaluate_notifications",
        "refresh_installed_rule_packs",
    ]
    assert all(call.kwargs["expires"].tzinfo for call in send.call_args_list)


def test_fx_dispatch_is_ordered_and_opt_in(monkeypatch):
    publish = Mock()
    make_chain = Mock(side_effect=lambda tasks: publish(list(tasks)))
    publisher = publish.return_value
    monkeypatch.setattr(lite_maintenance, "chain", make_chain)

    monkeypatch.setattr(lite_maintenance.settings, "fx_sync_mode", "on_demand")
    lite_maintenance.dispatch("fx")
    make_chain.assert_not_called()

    monkeypatch.setattr(lite_maintenance.settings, "fx_sync_mode", "scheduled")
    lite_maintenance.dispatch("fx")

    assert [task.task.rsplit(".", 1)[1] for task in publish.call_args.args[0]] == [
        "sync_fx_rates", "restamp_recurring_fx", "restamp_fallback_fx",
    ]
    assert all(task.immutable for task in publish.call_args.args[0])
    publisher.apply_async.assert_called_once_with()


def test_daily_dispatch_queues_market_prices(monkeypatch):
    send = Mock()
    monkeypatch.setattr(lite_maintenance.celery_app, "send_task", send)
    lite_maintenance.dispatch("daily")
    assert send.call_args.args == ("app.tasks.asset_tasks.refresh_market_prices",)


def test_automatic_cadences_publish_nothing_when_maintenance_is_manual(monkeypatch):
    send = Mock()
    publish = Mock()
    monkeypatch.setattr(lite_maintenance.celery_app, "send_task", send)
    monkeypatch.setattr(lite_maintenance, "chain", Mock(side_effect=lambda tasks: publish(list(tasks))))
    monkeypatch.setattr(lite_maintenance.settings, "maintenance_automatic_enabled", False)
    monkeypatch.setattr(lite_maintenance.settings, "fx_sync_mode", "scheduled")

    for cadence in ("hourly", "daily", "fx"):
        lite_maintenance.dispatch(cadence, automatic=True)

    send.assert_not_called()
    publish.assert_not_called()


def test_manual_fx_dispatch_publishes_the_chain_when_maintenance_is_manual(monkeypatch):
    publish = Mock()
    make_chain = Mock(side_effect=lambda tasks: publish(list(tasks)))
    monkeypatch.setattr(lite_maintenance, "chain", make_chain)
    monkeypatch.setattr(lite_maintenance.settings, "maintenance_automatic_enabled", False)
    monkeypatch.setattr(lite_maintenance.settings, "fx_sync_mode", "scheduled")

    lite_maintenance.dispatch("fx")

    publish.return_value.apply_async.assert_called_once_with()


def test_manual_single_jobs_still_dispatch_when_maintenance_is_manual(monkeypatch):
    send = Mock()
    monkeypatch.setattr(lite_maintenance.celery_app, "send_task", send)
    monkeypatch.setattr(lite_maintenance.settings, "maintenance_automatic_enabled", False)

    lite_maintenance.dispatch("recurring")
    lite_maintenance.dispatch("growth")

    assert [call.args[0] for call in send.call_args_list] == [
        "app.tasks.recurring_tasks.generate_all_recurring",
        "app.tasks.asset_tasks.apply_asset_growth_rules",
    ]


def test_nightly_backups_cadence_is_the_retained_schedule(monkeypatch):
    publish = Mock()
    make_chain = Mock(side_effect=lambda tasks: publish(list(tasks)))
    monkeypatch.setattr(lite_maintenance, "chain", make_chain)
    monkeypatch.setattr(lite_maintenance.settings, "maintenance_automatic_enabled", False)

    lite_maintenance.dispatch("backups")

    # The check runs, then notifications evaluate, so a recorded backup
    # failure is told before the next successful archive can clear it.
    assert [task.task for task in publish.call_args.args[0]] == [
        "app.tasks.backup_tasks.run_scheduled_backups",
        "app.tasks.notification_tasks.evaluate_notifications",
    ]
    publish.return_value.apply_async.assert_called_once_with()
    # The retained recovery chain outlives a wake-path outage of days,
    # not just one cadence.
    from datetime import datetime, timedelta, timezone

    expires = publish.call_args.args[0][0].options["expires"]
    assert expires > datetime.now(timezone.utc) + timedelta(days=1)
