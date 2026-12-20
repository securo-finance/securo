"""Expected counterparties and projections follow confirmed chronological charges."""
import uuid
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.models.payee import Payee
from app.models.reconciliation import ReconciliationSuggestion
from app.models.transaction import Transaction
from app.providers.base import TransactionData
from app.schemas.recurring_transaction import RecurringTransactionCreate, RecurringTransactionUpdate
from app.schemas.transaction import TransactionImport
from app.services import recurring_match_service as rms, reconciliation_rule_service, reconciliation_policy
from app.services.connection_service import _follow_posted_recurring
from app.services.import_service import import_transactions
from app.services.recurring_transaction_service import create_recurring_transaction, update_recurring_transaction, generate_pending
from app.services.reconciliation_engine import evaluate


async def bill_for(session, test_user, test_workspace, test_account, **overrides):
    return await create_recurring_transaction(session, test_workspace.id, test_user.id,
        RecurringTransactionCreate.model_validate(dict(description="Monthly utility", amount="100.00",
            currency=test_account.currency, type="debit", frequency="monthly",
            start_date=date(2026, 1, 10), account_id=test_account.id, **overrides)))


async def payee_for(session, test_user, test_workspace):
    payee = Payee(user_id=test_user.id, workspace_id=test_workspace.id, name="Example utility")
    session.add(payee)
    await session.flush()
    return payee


async def charge_for(session, test_user, test_workspace, test_account, bill, **overrides):
    values = dict(user_id=test_user.id, workspace_id=test_workspace.id, account_id=test_account.id,
        description="Generic transfer", amount=Decimal("110.00"), currency=test_account.currency,
        type="debit", date=date(2026, 1, 10), source="sync", status="posted",
        recurring_transaction_id=bill.id, payee_id=bill.payee_id)
    values.update(overrides)
    tx = Transaction(**values)
    session.add(tx)
    await session.flush()
    return tx


@pytest.mark.asyncio
async def test_expected_payee_distinguishes_generic_charges(session, test_user, test_workspace, test_account):
    payee = await payee_for(session, test_user, test_workspace)
    bill = await bill_for(session, test_user, test_workspace, test_account, payee_id=payee.id)
    args = (session, test_user.id, test_account.id, Decimal("100"), test_account.currency,
            "debit", date(2026, 1, 10), "Generic transfer")
    assert await rms.find_bill_for_incoming(*args) is None
    assert await rms.find_bill_for_incoming(*args, payee_id=uuid.uuid4()) is None
    assert await rms.find_bill_for_incoming(*args, payee_id=payee.id) is bill


@pytest.mark.asyncio
async def test_outside_tolerance_suggests_never_links_and_respects_disabled_rules(session, test_user, test_workspace, test_account):
    payee = await payee_for(session, test_user, test_workspace)
    bill = await bill_for(session, test_user, test_workspace, test_account,
                          payee_id=payee.id, amount_tolerance_percent=Decimal("10"))
    charge = await charge_for(session, test_user, test_workspace, test_account, bill,
                              amount=Decimal("400"), recurring_transaction_id=None)
    policy = await reconciliation_rule_service.resolve(session, test_workspace.id,
                reconciliation_policy.MATCH_RECURRING["node"])
    decision = evaluate(rms._as_movement(charge), [rms._as_occurrence(bill, charge.date)], rms._bill_policy(policy, bill))
    assert decision.port == "suggested"
    assert decision.expectation is not None
    assert decision.expectation.amount == Decimal("100")
    assert decision.strategy is not None
    assert decision.strategy.endswith(":expected_payee_amount")
    assert await rms.find_bill_for_incoming(session, test_user.id, test_account.id,
        charge.amount, charge.currency, charge.type, charge.date, charge.description, payee_id=payee.id) is None
    for strategy in policy["strategies"]:
        strategy["enabled"] = False
    assert evaluate(rms._as_movement(charge), [rms._as_occurrence(bill, charge.date)], rms._bill_policy(policy, bill)).port == "unmatched"


@pytest.mark.asyncio
async def test_follow_updates_amount_and_clears_stale_fx_only_when_enabled(session, test_user, test_workspace, test_account):
    bill = await bill_for(session, test_user, test_workspace, test_account)
    charge = await charge_for(session, test_user, test_workspace, test_account, bill)
    await rms.follow_last_amount(session, bill, charge)
    assert bill.amount == Decimal("100")
    bill.follow_last_amount = True
    bill.amount_primary = Decimal("999")
    bill.fx_rate_used = Decimal("9.99")
    await rms.follow_last_amount(session, bill, charge)
    assert bill.amount == Decimal("110")
    assert bill.amount_primary is None
    assert bill.fx_rate_used is None


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"status": "pending"}, {"is_ignored": True}, {"source": "recurring"},
    {"recurring_transaction_id": None}, {"payee_id": None}])
async def test_follow_ignores_unconfirmed_or_wrong_payee(session, test_user, test_workspace, test_account, changes):
    payee = await payee_for(session, test_user, test_workspace)
    bill = await bill_for(session, test_user, test_workspace, test_account, payee_id=payee.id, follow_last_amount=True)
    charge = await charge_for(session, test_user, test_workspace, test_account, bill, **changes)
    await rms.follow_last_amount(session, bill, charge)
    assert bill.amount == Decimal("100")


@pytest.mark.asyncio
async def test_historical_charge_does_not_overwrite_latest(session, test_user, test_workspace, test_account):
    bill = await bill_for(session, test_user, test_workspace, test_account, follow_last_amount=True)
    newer = await charge_for(session, test_user, test_workspace, test_account, bill, date=date(2026, 2, 10), amount=Decimal("120"))
    await rms.follow_last_amount(session, bill, newer)
    older = await charge_for(session, test_user, test_workspace, test_account, bill, date=date(2026, 1, 10))
    await rms.follow_last_amount(session, bill, older)
    assert bill.amount == Decimal("120")


@pytest.mark.asyncio
async def test_foreign_amount_converts_or_stays_unchanged_without_rate(session, test_user, test_workspace, test_account):
    bill = await bill_for(session, test_user, test_workspace, test_account, follow_last_amount=True)
    charge = await charge_for(session, test_user, test_workspace, test_account, bill, currency="USD")
    with patch("app.services.fx_rate_service.convert_or_none", new=AsyncMock(return_value=(None, None))):
        await rms.follow_last_amount(session, bill, charge)
    assert bill.amount == Decimal("100")
    with patch("app.services.fx_rate_service.convert_or_none", new=AsyncMock(return_value=(Decimal("550"), Decimal("5")))) as convert:
        await rms.follow_last_amount(session, bill, charge)
    assert bill.amount == Decimal("550")
    assert convert.await_args is not None
    assert convert.await_args.kwargs["allow_fetch"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_payee", [False, True])
async def test_import_upgrades_payee_placeholder_and_next_projection(session, test_user, test_workspace, test_account, changed_payee):
    payee = await payee_for(session, test_user, test_workspace)
    bill = await bill_for(session, test_user, test_workspace, test_account, payee_id=payee.id, follow_last_amount=True, amount_tolerance_percent=Decimal("20"))
    await generate_pending(session, test_user.id, up_to=date(2026, 1, 10))
    original_payee = payee
    if changed_payee:
        payee = Payee(name="New test merchant", workspace_id=test_workspace.id, user_id=test_user.id)
        session.add(payee)
        await session.flush()
        bill.payee_id = payee.id
        await session.flush()
    with patch("app.services.import_service.stamp_primary_amount", new=AsyncMock()):
        await import_transactions(session, test_workspace.id, test_user.id, test_account.id,
            [TransactionImport(description="Generic transfer", amount=Decimal("112.34"), date=date(2026, 1, 10), type="debit", currency=test_account.currency, payee_raw=payee.name)], "csv")
    await session.refresh(bill)
    rows = list((await session.scalars(select(Transaction).where(Transaction.recurring_transaction_id == bill.id))).all())
    assert len(rows) == 1
    assert rows[0].source == "csv"
    assert rows[0].amount == Decimal("112.34")
    assert rows[0].payee_id == original_payee.id
    assert bill.amount == Decimal("112.34")
    await generate_pending(session, test_user.id, up_to=date(2026, 2, 10))
    february = await session.scalar(select(Transaction).where(Transaction.recurring_transaction_id == bill.id, Transaction.date == date(2026, 2, 10)))
    assert february.amount == Decimal("112.34")


@pytest.mark.asyncio
async def test_create_edit_reject_unknown_payee_and_allow_clear(session, test_user, test_workspace, test_account):
    with pytest.raises(ValueError, match="Payee not found"):
        await bill_for(session, test_user, test_workspace, test_account, payee_id=uuid.uuid4())
    payee = await payee_for(session, test_user, test_workspace)
    bill = await bill_for(session, test_user, test_workspace, test_account, payee_id=payee.id)
    with pytest.raises(ValueError, match="Payee not found"):
        await update_recurring_transaction(session, bill.id, test_workspace.id, RecurringTransactionUpdate(payee_id=uuid.uuid4()))
    await update_recurring_transaction(session, bill.id, test_workspace.id, RecurringTransactionUpdate(payee_id=None, follow_last_amount=True))
    assert bill.payee_id is None
    assert bill.follow_last_amount is True


@pytest.mark.asyncio
@pytest.mark.parametrize("converted", [Decimal("0.00"), Decimal("10000000000000")])
async def test_unrepresentable_conversion_does_not_abort_charge(session, test_user, test_workspace, test_account, converted):
    bill = await bill_for(session, test_user, test_workspace, test_account, follow_last_amount=True)
    charge = await charge_for(session, test_user, test_workspace, test_account, bill, currency="USD")
    with patch("app.services.fx_rate_service.convert_or_none", new=AsyncMock(return_value=(converted, Decimal("1")))):
        await rms.follow_last_amount(session, bill, charge)
    assert bill.amount == Decimal("100")


@pytest.mark.asyncio
async def test_conversion_too_large_to_round_does_not_abort_charge(session, test_user, test_workspace, test_account):
    # A stored rate can make the product exceed Decimal's precision, so rounding
    # it raises before the amount bound is checked; the charge must still post.
    bill = await bill_for(session, test_user, test_workspace, test_account, follow_last_amount=True)
    charge = await charge_for(session, test_user, test_workspace, test_account, bill, currency="USD")
    with patch("app.services.fx_rate_service._resolve_rate", new=AsyncMock(return_value=Decimal("1e30"))):
        await rms.follow_last_amount(session, bill, charge)
    assert bill.amount == Decimal("100")


@pytest.mark.asyncio
async def test_generation_links_matching_payee_and_follows_actual(session, test_user, test_workspace, test_account):
    payee = await payee_for(session, test_user, test_workspace)
    bill = await bill_for(session, test_user, test_workspace, test_account, payee_id=payee.id,
                          follow_last_amount=True, amount_tolerance_percent=Decimal("20"))
    charge = await charge_for(session, test_user, test_workspace, test_account, bill,
                              recurring_transaction_id=None, amount=Decimal("115"))
    await generate_pending(session, test_user.id, up_to=charge.date)
    assert charge.recurring_transaction_id == bill.id
    assert bill.amount == Decimal("115")
    rows = list((await session.scalars(select(Transaction).where(Transaction.recurring_transaction_id == bill.id))).all())
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_follow_rescales_template_split(session, test_user, test_workspace, test_account, test_categories):
    from app.schemas.transaction_category_line import TransactionCategoryLinesInput
    bill = await bill_for(session, test_user, test_workspace, test_account, follow_last_amount=True,
        category_lines=TransactionCategoryLinesInput.model_validate({"share_type": "exact", "lines": [
            {"category_id": str(test_categories[0].id), "amount": "70"},
            {"category_id": str(test_categories[1].id), "amount": "30"},
        ]}))
    charge = await charge_for(session, test_user, test_workspace, test_account, bill, amount=Decimal("120"))
    await rms.follow_last_amount(session, bill, charge)
    await session.refresh(bill, ["category_lines"])
    assert [line.amount for line in bill.category_lines] == [Decimal("84"), Decimal("36")]
    assert sum(line.amount for line in bill.category_lines) == bill.amount


@pytest.mark.asyncio
async def test_payee_merge_and_delete_update_bill_settings(session, test_user, test_workspace, test_account):
    from app.services.payee_service import merge_payees, delete_payee
    source = await payee_for(session, test_user, test_workspace)
    target = Payee(user_id=test_user.id, workspace_id=test_workspace.id, name="Example consolidated utility")
    session.add(target)
    await session.flush()
    target_id = target.id
    bill = await bill_for(session, test_user, test_workspace, test_account, payee_id=source.id)
    await merge_payees(session, test_workspace.id, target_id, [source.id])
    await session.refresh(bill)
    assert bill.payee_id == target_id
    await delete_payee(session, target_id, test_workspace.id)
    await session.refresh(bill)
    assert bill.payee_id is None


@pytest.mark.asyncio
async def test_foreign_workspace_payee_rejected_and_viewer_cannot_edit(session, client, auth_headers, viewer_auth_headers, test_user, test_workspace, test_account):
    from app.models.workspace import Workspace
    other = Workspace(name="Other example workspace", created_by_user_id=test_user.id)
    session.add(other)
    await session.flush()
    foreign = Payee(user_id=test_user.id, workspace_id=other.id, name="Other example utility")
    session.add(foreign)
    await session.flush()
    bill = await bill_for(session, test_user, test_workspace, test_account)
    response = await client.patch(f"/api/recurring-transactions/{bill.id}", headers=auth_headers,
                                  json={"payee_id": str(foreign.id)})
    assert response.status_code == 400
    assert response.json()["detail"] == "Payee not found"
    response = await client.patch(f"/api/recurring-transactions/{bill.id}", headers=viewer_auth_headers,
                                  json={"follow_last_amount": True})
    assert response.status_code == 403
    await session.refresh(bill)
    assert bill.follow_last_amount is False


@pytest.mark.asyncio
async def test_expected_payee_policy_preserves_workspace_caps_and_similarity(session, test_user, test_workspace, test_account):
    payee = await payee_for(session, test_user, test_workspace)
    bill = await bill_for(session, test_user, test_workspace, test_account, payee_id=payee.id)
    charge = await charge_for(session, test_user, test_workspace, test_account, bill, amount=Decimal("400"))
    node = reconciliation_policy.MATCH_RECURRING["node"]
    policy = await reconciliation_rule_service.resolve(session, test_workspace.id, node)
    for strategy in policy["strategies"]:
        strategy.setdefault("when", {})["payees"] = {"in": [str(uuid.uuid4())]}
    assert evaluate(rms._as_movement(charge), [rms._as_occurrence(bill, charge.date)], rms._bill_policy(policy, bill)).port == "unmatched"
    policy = await reconciliation_rule_service.resolve(session, test_workspace.id, node)
    for strategy in policy["strategies"]:
        strategy.setdefault("when", {}).setdefault("amount", {})["max"] = "200"
    assert evaluate(rms._as_movement(charge), [rms._as_occurrence(bill, charge.date)], rms._bill_policy(policy, bill)).port == "unmatched"
    policy = await reconciliation_rule_service.resolve(session, test_workspace.id, node)
    for strategy in policy["strategies"]:
        await reconciliation_rule_service.upsert_override(session, test_workspace.id, test_user.id, node,
            strategy["id"], {"when": {"description_similarity": {"min": "0.9"}}})
    policy = await reconciliation_rule_service.resolve(session, test_workspace.id, node)
    assert evaluate(rms._as_movement(charge), [rms._as_occurrence(bill, charge.date)], rms._bill_policy(policy, bill)).port == "unmatched"


@pytest.mark.asyncio
async def test_recurring_scoped_token_roundtrips_new_settings(session, client, auth_headers, test_user, test_workspace, test_account):
    payee = await payee_for(session, test_user, test_workspace)
    payee_id = payee.id
    bill = await bill_for(session, test_user, test_workspace, test_account)
    response = await client.post("/api/access-tokens", headers=auth_headers,
        json={"name": "Example recurring automation", "scopes": ["recurring:read", "recurring:write"]})
    assert response.status_code == 201
    token = response.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    response = await client.patch(f"/api/recurring-transactions/{bill.id}", headers=headers,
                                  json={"payee_id": str(payee_id), "follow_last_amount": True})
    assert response.status_code == 200
    assert response.json()["payee_id"] == str(payee_id)
    assert response.json()["follow_last_amount"] is True
    response = await client.get("/api/recurring-transactions", headers=headers)
    assert response.status_code == 200
    assert response.json()[0]["follow_last_amount"] is True


@pytest.mark.asyncio
async def test_follow_rescales_a_split_committed_after_the_bill_was_loaded(session, test_user, test_workspace, test_account, test_categories):
    """A split saved by another writer after this session loaded the bill must
    still be rescaled: following re-reads `has_category_lines` under the lock."""
    from sqlalchemy import update
    from app.models.recurring_transaction import RecurringTransaction
    from app.models.recurring_transaction_category_line import RecurringTransactionCategoryLine
    bill = await bill_for(session, test_user, test_workspace, test_account, follow_last_amount=True)
    assert bill.has_category_lines is False
    session.add_all([
        RecurringTransactionCategoryLine(workspace_id=test_workspace.id, recurring_transaction_id=bill.id,
            category_id=test_categories[0].id, amount=Decimal("60"), position=0),
        RecurringTransactionCategoryLine(workspace_id=test_workspace.id, recurring_transaction_id=bill.id,
            category_id=test_categories[1].id, amount=Decimal("40"), position=1),
    ])
    await session.execute(update(RecurringTransaction).where(RecurringTransaction.id == bill.id)
        .values(has_category_lines=True).execution_options(synchronize_session=False))
    await session.flush()
    assert bill.has_category_lines is False  # this session still holds the old value
    charge = await charge_for(session, test_user, test_workspace, test_account, bill, amount=Decimal("110"))
    await rms.follow_last_amount(session, bill, charge)
    lines = list((await session.scalars(select(RecurringTransactionCategoryLine)
        .where(RecurringTransactionCategoryLine.recurring_transaction_id == bill.id)
        .order_by(RecurringTransactionCategoryLine.position))).all())
    assert bill.amount == Decimal("110")
    assert [line.amount for line in lines] == [Decimal("66"), Decimal("44")]


@pytest.mark.parametrize("frequency", ["weekly", "monthly"])
def test_nearest_past_occurrence_jumps_instead_of_walking_from_the_start(frequency):
    from datetime import date
    from types import SimpleNamespace

    from app.services import recurring_transaction_service as rts

    bill = SimpleNamespace(
        start_date=date(1, 1, 1), frequency=frequency, day_of_month=None, grace_days=0,
        business_day=None, count_saturdays=False, holiday_calendar=None,
        weekend_adjustment="none", end_date=None, next_occurrence=date(1, 1, 1),
    )
    steps = []
    real_advance = rts._advance_date

    def counted(*args, **kwargs):
        steps.append(1)
        return real_advance(*args, **kwargs)

    when = date(2026, 12, 8)
    with patch.object(rts, "_advance_date", side_effect=counted):
        nominal, effective = rts.nearest_occurrence(bill, when, include_past=True)
    assert len(steps) < 30
    assert abs((effective - when).days) <= (3 if frequency == "weekly" else 16)
    assert nominal.weekday() == date(1, 1, 1).weekday() if frequency == "weekly" else nominal.day == 1


async def pending_questions(session, bill):
    rows = await session.scalars(
        select(ReconciliationSuggestion.transaction_id).where(
            ReconciliationSuggestion.expectation_id == bill.id,
            ReconciliationSuggestion.status == "pending",
        )
    )
    return set(rows.all())


def statement_row(amount, on, payee):
    return TransactionImport(description="Generic transfer", amount=Decimal(amount), date=on,
                             type="debit", payee_raw=payee.name, external_id=str(uuid.uuid4()))


@pytest.mark.asyncio
async def test_paying_an_occurrence_retires_only_its_questions(session, test_user, test_workspace, test_account):
    payee = await payee_for(session, test_user, test_workspace)
    bill = await bill_for(session, test_user, test_workspace, test_account,
                          payee_id=payee.id, amount_tolerance_percent=Decimal("10"))

    async def bring(*rows):
        await import_transactions(session, test_workspace.id, test_user.id, test_account.id,
                                  list(rows), source="import", detect_duplicates=False)

    await bring(statement_row("400.00", date(2026, 1, 8), payee),
                statement_row("500.00", date(2026, 1, 9), payee),
                statement_row("600.00", date(2026, 2, 9), payee))
    assert len(await pending_questions(session, bill)) == 3
    await bring(statement_row("100.00", date(2026, 1, 10), payee))

    left = await pending_questions(session, bill)
    assert len(left) == 1
    charge = await session.get(Transaction, left.pop())
    assert charge is not None and charge.date == date(2026, 2, 9)


@pytest.mark.asyncio
async def test_upgraded_placeholder_converts_at_the_payment_date(session, test_user, test_workspace, test_account):
    payee = await payee_for(session, test_user, test_workspace)
    bill = await bill_for(session, test_user, test_workspace, test_account, payee_id=payee.id,
                          follow_last_amount=True, amount_tolerance_percent=Decimal("20"))
    await generate_pending(session, test_user.id, up_to=date(2026, 1, 10))
    bill.currency = "EUR" if test_account.currency != "EUR" else "USD"
    await session.flush()
    rate = AsyncMock(return_value=(Decimal("100"), Decimal("1")))
    with patch("app.services.recurring_match_service.find_placeholder_for_incoming",
               new=AsyncMock(return_value=await session.scalar(select(Transaction).where(
                   Transaction.recurring_transaction_id == bill.id)))), \
         patch("app.services.fx_rate_service.convert_or_none", new=rate):
        await import_transactions(session, test_workspace.id, test_user.id, test_account.id,
                                  [statement_row("105.00", date(2026, 1, 12), payee)],
                                  source="import", detect_duplicates=False)
    assert [call.args[4] for call in rate.await_args_list if call.kwargs.get("allow_fetch") is False] == [date(2026, 1, 12)]


@pytest.mark.asyncio
async def test_pending_synced_charge_leaves_the_questions_until_it_posts(session, test_user, test_workspace, test_account):
    payee = await payee_for(session, test_user, test_workspace)
    bill = await bill_for(session, test_user, test_workspace, test_account, payee_id=payee.id)
    purchase = await charge_for(session, test_user, test_workspace, test_account, bill,
                                amount=Decimal("400"), recurring_transaction_id=None)
    session.add(ReconciliationSuggestion(
        workspace_id=test_workspace.id, transaction_id=purchase.id, expectation_kind="recurring",
        expectation_id=bill.id, amount=Decimal("400"), node="match_recurring", strategy_id="expected_payee_amount"))
    await session.flush()
    charge = await charge_for(session, test_user, test_workspace, test_account, bill, status="pending")

    # A hold can still be withdrawn by the bank, so it must not close the question for good.
    await _follow_posted_recurring(session, charge, TransactionData(
        external_id="sent", description=charge.description, amount=charge.amount,
        date=charge.date, type=charge.type, currency=charge.currency, status=charge.status,
    ))
    assert await pending_questions(session, bill) == {purchase.id}
    assert bill.amount == Decimal("100")

    charge.status = "posted"
    await _follow_posted_recurring(session, charge, TransactionData(
        external_id="sent", description=charge.description, amount=charge.amount,
        date=charge.date, type=charge.type, currency=charge.currency, status=charge.status,
    ))
    assert await pending_questions(session, bill) == set()


def test_advance_past_jumps_straight_past_a_far_occurrence():
    from app.models.recurring_transaction import RecurringTransaction

    bill = RecurringTransaction(
        next_occurrence=date(2010, 1, 4), frequency="weekly", day_of_month=None,
        start_date=date(2010, 1, 4), end_date=None, is_active=True,
    )
    rms.advance_past(bill, date(2026, 12, 7), target=date(2026, 12, 7))
    assert bill.next_occurrence == date(2026, 12, 14)

    # A pointer already past the occurrence is never moved back.
    rms.advance_past(bill, date(2026, 11, 30), target=date(2026, 11, 30))
    assert bill.next_occurrence == date(2026, 12, 14)


@pytest.mark.asyncio
async def test_generation_after_following_uses_the_bills_new_category(
    session, test_user, test_workspace, test_account, test_categories,
):
    """A followed amount that cannot keep the split leaves the bill on its largest
    category; the occurrences generated after it in the same run carry that one."""
    from app.schemas.transaction_category_line import TransactionCategoryLinesInput

    bill = await bill_for(session, test_user, test_workspace, test_account, follow_last_amount=True,
        amount_tolerance_percent=Decimal("50"),
        category_lines=TransactionCategoryLinesInput.model_validate({"share_type": "exact", "lines": [
            {"category_id": str(test_categories[0].id), "amount": "10.01"},
            {"category_id": str(test_categories[1].id), "amount": "89.98"},
            {"category_id": str(test_categories[2].id), "amount": "0.01"},
        ]}))
    await charge_for(session, test_user, test_workspace, test_account, bill,
                     recurring_transaction_id=None, amount=Decimal("50.01"),
                     description="Monthly utility", source="manual")

    await generate_pending(session, test_user.id, up_to=date(2026, 2, 10))

    assert bill.amount == Decimal("50.01")
    assert bill.has_category_lines is False
    assert bill.category_id == test_categories[1].id
    february = await session.scalar(select(Transaction).where(
        Transaction.recurring_transaction_id == bill.id, Transaction.source == "recurring"))
    assert february is not None and february.date == date(2026, 2, 10)
    assert february.category_id == test_categories[1].id


@pytest.mark.asyncio
async def test_follow_keeps_the_latest_payment_not_the_latest_occurrence(
    session, test_user, test_workspace, test_account,
):
    """Filled placeholders keep their occurrence dates; following goes by the
    day each one was paid."""
    bill = await bill_for(session, test_user, test_workspace, test_account, follow_last_amount=True)
    later_occurrence = await charge_for(session, test_user, test_workspace, test_account, bill,
                                        date=date(2026, 1, 8), amount=Decimal("110"))
    await rms.follow_last_amount(session, bill, later_occurrence, paid_on=date(2026, 1, 6))
    assert bill.amount == Decimal("110")

    earlier_occurrence = await charge_for(session, test_user, test_workspace, test_account, bill,
                                          date=date(2026, 1, 1), amount=Decimal("100"))
    await rms.follow_last_amount(session, bill, earlier_occurrence, paid_on=date(2026, 1, 7))
    assert bill.amount == Decimal("100")

    # A payment made before the one followed does not take its place.
    older = await charge_for(session, test_user, test_workspace, test_account, bill,
                             date=date(2026, 1, 15), amount=Decimal("120"))
    await rms.follow_last_amount(session, bill, older, paid_on=date(2026, 1, 5))
    assert bill.amount == Decimal("100")


@pytest.mark.asyncio
async def test_a_runs_card_follows_wait_for_its_mirrors_and_go_by_payment_day(
    session, test_user, test_workspace,
):
    """On a card, a sync's follows wait until its mirrors are set aside, then run
    by the day each was paid: the latest counted payment wins, and a charge set
    aside follows nothing."""
    from app.models.account import Account

    card = Account(user_id=test_user.id, workspace_id=test_workspace.id, name="Card",
                   type="credit_card", balance=Decimal("0"), currency="BRL")
    session.add(card)
    await session.flush()
    bill = await bill_for(session, test_user, test_workspace, card, follow_last_amount=True)
    paid_jan_7 = await charge_for(session, test_user, test_workspace, card, bill,
                                  date=date(2026, 1, 1), amount=Decimal("100"))
    paid_jan_6 = await charge_for(session, test_user, test_workspace, card, bill,
                                  date=date(2026, 1, 8), amount=Decimal("110"))
    mirror = await charge_for(session, test_user, test_workspace, card, bill,
                              date=date(2026, 1, 15), amount=Decimal("500"))

    with rms.deferred_following(session):
        await rms.follow_last_amount(session, bill, paid_jan_7, paid_on=date(2026, 1, 7))
        await rms.follow_last_amount(session, bill, mirror, paid_on=date(2026, 1, 9))
        await rms.follow_last_amount(session, bill, paid_jan_6, paid_on=date(2026, 1, 6))
        assert bill.amount == Decimal("100")
        mirror.is_ignored = True
        await rms.run_deferred_following(session)

    assert bill.amount == Decimal("100")
    assert bill.last_followed_on == date(2026, 1, 7)


@pytest.mark.asyncio
async def test_the_first_follow_goes_by_its_payment_day(session, test_user, test_workspace, test_account):
    """A later occurrence linked while the bill did not follow amounts does not
    keep the first followed payment from counting."""
    bill = await bill_for(session, test_user, test_workspace, test_account)
    await charge_for(session, test_user, test_workspace, test_account, bill,
                     date=date(2026, 1, 8), amount=Decimal("110"))
    bill.follow_last_amount = True
    paid = await charge_for(session, test_user, test_workspace, test_account, bill,
                            date=date(2026, 1, 1), amount=Decimal("120"))

    await rms.follow_last_amount(session, bill, paid, paid_on=date(2026, 1, 9))

    assert bill.amount == Decimal("120")
    assert bill.last_followed_on == date(2026, 1, 9)


@pytest.mark.asyncio
async def test_a_newer_payment_without_a_rate_still_keeps_an_older_one_out(
    session, test_user, test_workspace, test_account,
):
    """A newer payment whose currency has no rate is not followed, but an older
    payment that arrives later does not take the bill over either."""
    bill = await bill_for(session, test_user, test_workspace, test_account, follow_last_amount=True)
    newer = await charge_for(session, test_user, test_workspace, test_account, bill,
                             date=date(2026, 2, 10), currency="USD")
    older = await charge_for(session, test_user, test_workspace, test_account, bill,
                             date=date(2026, 1, 10), amount=Decimal("130"))

    with patch("app.services.fx_rate_service.convert_or_none", new=AsyncMock(return_value=(None, None))):
        await rms.follow_last_amount(session, bill, newer)
    await rms.follow_last_amount(session, bill, older)

    assert bill.amount == Decimal("100")
    assert bill.last_followed_on == date(2026, 2, 10)
