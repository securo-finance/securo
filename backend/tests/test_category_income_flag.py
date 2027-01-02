"""The category decides whether a credit is income or money back (#1177).

A month with a salary of 1000 in an income category, a grocery run of 100,
a refund of 30 filed under Groceries and a gift of 50 with no category: the
refund nets Groceries (70 of spending), the salary and the uncategorised
gift stay income (1050), in every view that shows income and expenses.
"""

import io
import json
import uuid
import zipfile
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.app_clock import app_today
from app.models.category import Category
from app.models.transaction import Transaction
from app.services import budget_service, dashboard_service
from app.services.report_service import get_income_expenses_report

MONTH = app_today().replace(day=1)


@pytest.fixture
async def month(session, test_user, test_account, test_workspace):
    async def category(name, is_income=False):
        cat = Category(
            user_id=test_user.id, workspace_id=test_workspace.id,
            name=name, icon="x", color="#000000", is_income=is_income,
        )
        session.add(cat)
        await session.flush()
        return cat

    async def tx(amount, type_, category_id):
        session.add(Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=test_account.id, description="Row", amount=Decimal(amount),
            currency=test_account.currency, date=MONTH, type=type_,
            source="manual", category_id=category_id,
        ))
        await session.flush()

    salary = await category("Salary", is_income=True)
    groceries = await category("Groceries")
    await tx("1000", "credit", salary.id)
    await tx("100", "debit", groceries.id)
    await tx("30", "credit", groceries.id)
    await tx("50", "credit", None)
    await session.commit()
    return {"salary": salary, "groceries": groceries}


@pytest.mark.asyncio
async def test_dashboard_summary_nets_the_refund(session, test_user, test_workspace, month):
    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)

    assert summary.monthly_income == pytest.approx(1050.0)
    assert summary.monthly_expenses == pytest.approx(70.0)
    assert summary.monthly_income_primary == pytest.approx(1050.0)
    assert summary.monthly_expenses_primary == pytest.approx(70.0)


@pytest.mark.asyncio
async def test_spending_by_category_nets_the_refund(session, test_user, test_workspace, month):
    spending = await dashboard_service.get_spending_by_category(
        session, test_workspace.id, test_user.id
    )

    assert {row.category_id: row.total for row in spending} == {
        str(month["groceries"].id): pytest.approx(70.0)
    }


@pytest.mark.asyncio
async def test_monthly_trend_nets_the_refund(session, test_user, test_workspace, month):
    trend = await dashboard_service.get_monthly_trend(
        session, test_workspace.id, test_user.id, months=1
    )

    current = next(row for row in trend if row.month == MONTH.strftime("%Y-%m"))
    assert (current.income, current.expenses) == (pytest.approx(1050.0), pytest.approx(70.0))


@pytest.mark.asyncio
async def test_report_nets_the_refund_in_its_category(session, test_user, test_workspace, month):
    report = await get_income_expenses_report(session, test_workspace.id, test_user.id, months=1)

    current = next(p for p in report.trend if p.date == MONTH.strftime("%Y-%m"))
    assert current.breakdowns["income"] == pytest.approx(1050.0)
    assert current.breakdowns["expenses"] == pytest.approx(70.0)
    trend = {(item.key, item.group): item.total for item in report.category_trend}
    assert trend[(str(month["groceries"].id), "expenses")] == pytest.approx(70.0)
    assert (str(month["groceries"].id), "income") not in trend


@pytest.mark.asyncio
async def test_budget_nets_only_money_back(session, test_user, test_workspace, month):
    actual = {
        row.category_id: row.actual_amount
        for row in await budget_service.get_budget_vs_actual(session, test_workspace.id, test_user.id)
    }

    assert actual[month["groceries"].id] == Decimal("70")
    # A salary is not a refund on the salary category.
    assert actual.get(month["salary"].id, Decimal("0")) == Decimal("0")


@pytest.mark.asyncio
async def test_list_totals_net_the_refund(client, auth_headers, month):
    response = await client.get("/api/transactions", headers=auth_headers)

    assert response.status_code == 200
    summary = response.json()["summary"]
    assert summary["income"] == pytest.approx(1050.0)
    assert summary["expense"] == pytest.approx(70.0)
    assert summary["net"] == pytest.approx(980.0)


@pytest.mark.asyncio
async def test_flagging_the_category_as_income_turns_the_refund_back_into_income(
    session, test_user, test_workspace, month
):
    month["groceries"].is_income = True
    await session.commit()

    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)

    assert summary.monthly_income == pytest.approx(1080.0)
    assert summary.monthly_expenses == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_the_flag_is_read_and_written_through_the_api(client, auth_headers):
    created = await client.post(
        "/api/categories", headers=auth_headers,
        json={"name": "Freelance", "icon": "x", "color": "#000000", "is_income": True},
    )
    assert created.status_code in (200, 201), created.text
    assert created.json()["is_income"] is True

    updated = await client.patch(
        f"/api/categories/{created.json()['id']}", headers=auth_headers, json={"is_income": False},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["is_income"] is False


@pytest.mark.asyncio
async def test_default_income_categories_carry_the_flag(session, test_user, test_workspace):
    from app.services.category_service import create_default_categories

    categories = await create_default_categories(
        session, test_user.id, "en", workspace_id=test_workspace.id
    )

    flagged = {cat.name for cat in categories if cat.is_income}
    assert flagged == {"Salary & Income"}


async def _row(session, user, account, amount, type_, category_id, **extra):
    row = Transaction(
        id=uuid.uuid4(), user_id=user.id, workspace_id=account.workspace_id,
        account_id=account.id, description="Row", amount=Decimal(amount),
        currency=account.currency, date=MONTH, type=type_, source="manual",
        category_id=category_id, **extra,
    )
    session.add(row)
    await session.flush()
    return row


async def _actuals(session, workspace, user):
    return {
        row.category_id: row
        for row in await budget_service.get_budget_vs_actual(session, workspace.id, user.id)
    }


@pytest.mark.asyncio
async def test_more_money_back_than_spending_is_a_negative_expense_everywhere(
    session, test_user, test_account, test_workspace, month
):
    """Floored to zero or made positive, the 100 that came back would leave
    the net income of the month."""
    await _row(session, test_user, test_account, "170", "credit", month["groceries"].id)
    await session.commit()

    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)
    assert summary.monthly_expenses == pytest.approx(-100.0)
    assert summary.monthly_expenses_primary == pytest.approx(-100.0)
    assert summary.projected_expenses == pytest.approx(-100.0)

    trend = await dashboard_service.get_monthly_trend(
        session, test_workspace.id, test_user.id, months=1
    )
    current = next(row for row in trend if row.month == MONTH.strftime("%Y-%m"))
    assert current.expenses == pytest.approx(-100.0)

    report = await get_income_expenses_report(session, test_workspace.id, test_user.id, months=1)
    point = next(p for p in report.trend if p.date == MONTH.strftime("%Y-%m"))
    assert point.breakdowns["expenses"] == pytest.approx(-100.0)


@pytest.mark.asyncio
async def test_only_money_back_takes_expenses_below_zero(
    session, test_user, test_account, test_workspace, month
):
    """Others owing more than the 100 spent leave no spending, not a negative
    one; the 30 that came back still counts."""
    from app.models.group import Group, GroupMember
    from app.models.transaction_split import TransactionSplit

    group = Group(
        user_id=test_user.id, workspace_id=test_workspace.id, name="Trip",
        default_currency=test_account.currency,
    )
    session.add(group)
    await session.flush()
    friend = GroupMember(group_id=group.id, workspace_id=test_workspace.id, name="Friend")
    session.add(friend)
    purchase = await _row(session, test_user, test_account, "10", "debit", month["groceries"].id)
    await session.flush()
    session.add(TransactionSplit(
        transaction_id=purchase.id, workspace_id=test_workspace.id,
        group_member_id=friend.id, share_amount=Decimal("500"),
    ))
    await session.commit()

    trend = await dashboard_service.get_monthly_trend(
        session, test_workspace.id, test_user.id, months=1
    )
    current = next(row for row in trend if row.month == MONTH.strftime("%Y-%m"))
    assert current.expenses == pytest.approx(-30.0)
    report = await get_income_expenses_report(session, test_workspace.id, test_user.id, months=1)
    point = next(p for p in report.trend if p.date == MONTH.strftime("%Y-%m"))
    assert point.breakdowns["expenses"] == pytest.approx(-30.0)


@pytest.mark.asyncio
async def test_percentages_leave_out_a_category_with_more_back_than_spent(
    session, test_user, test_account, test_workspace, month
):
    travel = Category(
        user_id=test_user.id, workspace_id=test_workspace.id, name="Travel", icon="x", color="#000000"
    )
    session.add(travel)
    await session.flush()
    await _row(session, test_user, test_account, "50", "credit", travel.id)
    await session.commit()

    spending = await dashboard_service.get_spending_by_category(
        session, test_workspace.id, test_user.id
    )

    assert [(row.category_id, row.percentage) for row in spending] == [
        (str(month["groceries"].id), pytest.approx(100.0))
    ]


@pytest.mark.asyncio
async def test_a_pending_refund_lowers_the_budget_projection(
    session, test_user, test_account, test_workspace, month
):
    await _row(
        session, test_user, test_account, "20", "credit", month["groceries"].id, status="pending"
    )
    await _row(
        session, test_user, test_account, "500", "credit", month["salary"].id, status="pending"
    )
    await session.commit()

    actual = await _actuals(session, test_workspace, test_user)

    row = actual[month["groceries"].id]
    assert (row.actual_amount, row.projected_amount) == (Decimal("70"), Decimal("50"))
    assert month["salary"].id not in actual or actual[month["salary"].id].projected_amount == 0


@pytest.mark.asyncio
async def test_an_income_credit_linked_to_an_expense_leaves_the_budget_at_nothing(
    session, test_user, test_account, test_workspace, month
):
    """The credit is in no budget total, so nothing is added back for it."""
    from app.models.reimbursement_allocation import ReimbursementAllocation

    travel = Category(
        user_id=test_user.id, workspace_id=test_workspace.id, name="Travel", icon="x", color="#000000"
    )
    session.add(travel)
    await session.flush()
    expense = await _row(session, test_user, test_account, "100", "debit", travel.id)
    credit = await _row(session, test_user, test_account, "100", "credit", month["salary"].id)
    session.add(ReimbursementAllocation(
        workspace_id=test_workspace.id, anchor_id=expense.id,
        counterpart_id=credit.id, amount=Decimal("100"),
    ))
    await session.commit()

    actual = await _actuals(session, test_workspace, test_user)

    assert travel.id not in actual or actual[travel.id].actual_amount == 0
    assert month["salary"].id not in actual or actual[month["salary"].id].actual_amount == 0


@pytest.mark.asyncio
async def test_a_settled_split_credit_comes_off_each_lines_own_total(
    session, test_user, test_account, test_workspace, month
):
    """Half pay, half refund, all of it a settlement: nothing of it is left
    in either total."""
    from app.models.group import Group, GroupMember
    from app.models.group_settlement import GroupSettlement
    from app.models.transaction_category_line import TransactionCategoryLine

    credit = await _row(
        session, test_user, test_account, "100", "credit", None, has_category_lines=True
    )
    for position, name in enumerate(("salary", "groceries")):
        session.add(TransactionCategoryLine(
            workspace_id=test_workspace.id, transaction_id=credit.id,
            category_id=month[name].id, amount=Decimal("50"), position=position,
        ))
    group = Group(
        user_id=test_user.id, workspace_id=test_workspace.id, name="Trip",
        default_currency=test_account.currency,
    )
    session.add(group)
    await session.flush()
    members = [
        GroupMember(group_id=group.id, workspace_id=test_workspace.id, name=name, is_self=me)
        for name, me in (("Me", True), ("Friend", False))
    ]
    session.add_all(members)
    await session.flush()
    session.add(GroupSettlement(
        group_id=group.id, workspace_id=test_workspace.id, from_member_id=members[1].id,
        to_member_id=members[0].id, amount=Decimal("100"), currency=test_account.currency,
        date=MONTH, receiver_transaction_id=credit.id,
    ))
    await session.commit()

    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)
    assert (summary.monthly_income, summary.monthly_expenses) == (
        pytest.approx(1050.0), pytest.approx(70.0)
    )
    report = await get_income_expenses_report(session, test_workspace.id, test_user.id, months=1)
    point = next(p for p in report.trend if p.date == MONTH.strftime("%Y-%m"))
    assert point.breakdowns["income"] == pytest.approx(1050.0)
    assert point.breakdowns["expenses"] == pytest.approx(70.0)
    actual = await _actuals(session, test_workspace, test_user)
    assert actual[month["groceries"].id].actual_amount == Decimal("70")


@pytest.mark.asyncio
async def test_a_backup_without_the_flag_is_marked_as_the_migration_marks_it(
    session, test_user, test_workspace
):
    from sqlalchemy import select

    from app.services import backup_service

    def entry(**values):
        return {"id": str(uuid.uuid4()), "user_id": str(test_user.id),
                "workspace_id": str(test_workspace.id), "icon": "x", "color": "#000000", **values}

    groups = [entry(name=name, position=i) for i, name in enumerate(("Renda", "Housing"))]
    wanted = {"Salary & Income": True, "Freelance": True, "Rent": False, "Loose": False, "Kept": False,
              "salary & income": False}
    categories = [
        entry(name="Salary & Income", group_id=None),
        entry(name="Freelance", group_id=groups[0]["id"]),
        entry(name="Rent", group_id=groups[1]["id"]),
        entry(name="Loose", group_id=None),
        # Migration 169 matches names exactly, so this one stays a spending one.
        entry(name="salary & income", group_id=None),
        # A current backup says so itself, whatever the group.
        entry(name="Kept", group_id=groups[0]["id"], is_income=False),
    ]
    archive = backup_service.build_backup_archive({
        "metadata.json": {
            "format_version": backup_service.FORMAT_VERSION, "content": "configuration",
            "workspace_id": str(test_workspace.id), "workspace_name": test_workspace.name,
            "entity_counts": {"category_groups": 2, "categories": 5}, "warnings": [],
        },
        "category_groups.json": groups,
        "categories.json": categories,
    })

    result = await backup_service.restore_backup_bytes(
        session, data=archive, target_user_id=test_user.id, current_workspace=test_workspace,
        content=backup_service.BackupContent.configuration,
        mode=backup_service.BackupRestoreMode.new_workspace,
    )

    rows = await session.execute(
        select(Category.name, Category.is_income).where(Category.workspace_id == result.workspace_id)
    )
    assert dict(rows.tuples().all()) == wanted


async def _archive_without_the_flag(session, workspace, content=None) -> bytes:
    """The workspace's backup as written before migration 169."""
    from app.services import backup_service

    current = await backup_service.build_backup_zip(
        session, workspace, content=content or backup_service.BackupContent.both
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(current)) as source, zipfile.ZipFile(buffer, "w") as target:
        for name in source.namelist():
            data = source.read(name)
            if name == "categories.json":
                rows = json.loads(data)
                for row in rows:
                    del row["is_income"]
                data = json.dumps(rows).encode()
            target.writestr(name, data)
    return buffer.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["both", "configuration"])
async def test_an_old_backup_marks_the_categories_with_only_credits(
    session, test_user, test_workspace, month, content
):
    """As migrations 169 and 170 do: a category whose credits outweigh its
    debits is income, and a split row counts through its lines."""
    from app.models.transaction_category_line import TransactionCategoryLine
    from app.services import backup_service

    ids = {name: uuid.uuid4() for name in ("Freelance", "Rent received", "Trips", "Payroll", "Abroad", "Dupes")}
    session.add_all([
        Category(id=id_, user_id=test_user.id, workspace_id=test_workspace.id,
                 name=name, icon="x", color="#000000")
        for name, id_ in ids.items()
    ])
    account_id = await session.scalar(select(Transaction.account_id).limit(1))
    for type_, amount, category, lines, extra in (
        ("credit", "10", "Freelance", (), {}),
        ("credit", "10", "Trips", (), {}),
        ("credit", "10", None, ("Rent received",), {}),
        ("debit", "10", None, ("Trips",), {}),
        # A salary with a fee charged to it (#1034).
        ("credit", "5000", "Payroll", (), {}),
        ("debit", "55.37", "Payroll", (), {}),
        # A refund of 100 JPY is less than a purchase of 80 in the primary currency.
        ("debit", "80", "Abroad", (), {}),
        ("credit", "100", "Abroad", (), {"currency": "JPY", "amount_primary": Decimal("0.67")}),
        # An ignored duplicate does not count.
        ("debit", "100", "Dupes", (), {}),
        ("credit", "20", "Dupes", (), {}),
        ("credit", "1000", "Dupes", (), {"is_ignored": True}),
    ):
        tx = Transaction(**{
            "id": uuid.uuid4(), "user_id": test_user.id, "workspace_id": test_workspace.id,
            "account_id": account_id, "description": "Row", "amount": Decimal(amount), "currency": "BRL",
            "date": MONTH, "type": type_, "source": "manual",
            "category_id": ids[category] if category else None, "has_category_lines": bool(lines),
            **extra,
        })
        session.add(tx)
        await session.flush()
        for position, name in enumerate(lines):
            session.add(TransactionCategoryLine(
                workspace_id=test_workspace.id, transaction_id=tx.id, category_id=ids[name],
                amount=Decimal(amount), position=position,
            ))
    await session.commit()

    archive = await _archive_without_the_flag(session, test_workspace)
    result = await backup_service.restore_backup_bytes(
        session, data=archive, target_user_id=test_user.id, current_workspace=test_workspace,
        content=backup_service.BackupContent(content),
        mode=backup_service.BackupRestoreMode.new_workspace,
    )

    rows = await session.execute(
        select(Category.name, Category.is_income).where(Category.workspace_id == result.workspace_id)
    )
    assert dict(rows.tuples().all()) == {
        "Salary": True, "Groceries": False, "Freelance": True, "Rent received": True, "Trips": False,
        "Payroll": True, "Abroad": False, "Dupes": False,
    }


@pytest.mark.asyncio
async def test_a_default_category_a_rule_pack_adds_carries_the_flag(session, test_user, test_workspace):
    from sqlalchemy import select

    from app.services.rule_service import ensure_default_categories

    await ensure_default_categories(session, test_workspace.id, test_user.id, {"salary", "groceries"}, "en")
    rows = await session.execute(
        select(Category.name, Category.is_income).where(Category.workspace_id == test_workspace.id)
    )
    assert dict(rows.tuples().all()) == {"Salary & Income": True, "Groceries": False}


async def _settle(session, workspace, account, credit, amount):
    from app.models.group import Group, GroupMember
    from app.models.group_settlement import GroupSettlement

    group = Group(user_id=credit.user_id, workspace_id=workspace.id, name="Trip",
                  default_currency=account.currency)
    session.add(group)
    await session.flush()
    members = [
        GroupMember(group_id=group.id, workspace_id=workspace.id, name=name, is_self=me)
        for name, me in (("Me", True), ("Friend", False))
    ]
    session.add_all(members)
    await session.flush()
    session.add(GroupSettlement(
        group_id=group.id, workspace_id=workspace.id, from_member_id=members[1].id,
        to_member_id=members[0].id, amount=Decimal(amount), currency=account.currency,
        date=MONTH, receiver_transaction_id=credit.id,
    ))
    return members


@pytest.mark.asyncio
async def test_a_settled_credit_partly_moved_elsewhere_settles_only_its_counted_part(
    session, test_user, test_account, test_workspace, month
):
    """Half groceries, half a transfer-like line: the settled 100 is shared
    over both, so groceries give back only their 50."""
    from app.models.transaction_category_line import TransactionCategoryLine

    moved = Category(user_id=test_user.id, workspace_id=test_workspace.id, name="Moved",
                     icon="x", color="#000000", treat_as_transfer=True)
    session.add(moved)
    credit = await _row(session, test_user, test_account, "100", "credit", None, has_category_lines=True)
    for position, cat in enumerate((month["groceries"], moved)):
        session.add(TransactionCategoryLine(
            workspace_id=test_workspace.id, transaction_id=credit.id, category_id=cat.id,
            amount=Decimal("50"), position=position,
        ))
    await _settle(session, test_workspace, test_account, credit, "100")
    await session.commit()

    actual = await _actuals(session, test_workspace, test_user)
    assert actual[month["groceries"].id].actual_amount == Decimal("70")
    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)
    assert summary.monthly_expenses == pytest.approx(70.0)


@pytest.mark.asyncio
async def test_a_settled_credit_in_three_lines_leaves_no_cent(
    session, test_user, test_account, test_workspace, month
):
    from app.models.transaction_category_line import TransactionCategoryLine

    credit = await _row(session, test_user, test_account, "3", "credit", None,
                        has_category_lines=True, amount_primary=Decimal("1"))
    for position, name in enumerate(("salary", "groceries", "salary")):
        session.add(TransactionCategoryLine(
            workspace_id=test_workspace.id, transaction_id=credit.id, category_id=month[name].id,
            amount=Decimal("1"), position=position,
        ))
    await _settle(session, test_workspace, test_account, credit, "3")
    await session.commit()

    report = await get_income_expenses_report(session, test_workspace.id, test_user.id, months=1)
    point = next(p for p in report.trend if p.date == MONTH.strftime("%Y-%m"))
    assert (point.breakdowns["income"], point.breakdowns["expenses"]) == (
        pytest.approx(1050.0), pytest.approx(70.0)
    )


@pytest.mark.asyncio
async def test_a_settled_refund_does_not_take_expenses_below_zero(
    session, test_user, test_account, test_workspace, month
):
    """Others owe more than was spent, and the 30 refund was settled in
    full: nothing came back, so expenses stop at zero."""
    from app.models.transaction_split import TransactionSplit

    refund = (await session.execute(
        select(Transaction).where(
            Transaction.type == "credit", Transaction.category_id == month["groceries"].id
        )
    )).scalar_one()
    members = await _settle(session, test_workspace, test_account, refund, "30")
    purchase = (await session.execute(
        select(Transaction).where(Transaction.type == "debit")
    )).scalar_one()
    session.add(TransactionSplit(transaction_id=purchase.id, workspace_id=test_workspace.id,
                                 group_member_id=members[1].id, share_amount=Decimal("500")))
    await session.commit()

    trend = await dashboard_service.get_monthly_trend(session, test_workspace.id, test_user.id, months=1)
    current = next(row for row in trend if row.month == MONTH.strftime("%Y-%m"))
    assert current.expenses == pytest.approx(0.0)
    report = await get_income_expenses_report(session, test_workspace.id, test_user.id, months=1)
    point = next(p for p in report.trend if p.date == MONTH.strftime("%Y-%m"))
    assert point.breakdowns["expenses"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_the_cards_drill_downs_list_what_each_card_counts(client, auth_headers, month):
    """The income card opens the income rows and the expenses card the
    spending, with the refund filed under Groceries: each list totals as its
    card does."""
    def listed(rows):
        return sorted((row["type"], float(row["amount"])) for row in rows)

    income = await client.get("/api/transactions", headers=auth_headers, params={"type": "income"})
    expense = await client.get("/api/transactions", headers=auth_headers, params={"type": "expense"})

    assert income.status_code == expense.status_code == 200
    assert listed(income.json()["items"]) == [("credit", 50.0), ("credit", 1000.0)]
    assert listed(expense.json()["items"]) == [("credit", 30.0), ("debit", 100.0)]
    assert expense.json()["summary"]["expense"] == pytest.approx(70.0)
    assert income.json()["summary"]["income"] == pytest.approx(1050.0)


@pytest.mark.asyncio
async def test_a_split_credit_lists_in_each_card_with_its_own_part(
    client, auth_headers, session, test_user, test_account, test_workspace, month
):
    from app.models.transaction_category_line import TransactionCategoryLine

    credit = await _row(session, test_user, test_account, "40", "credit", None, has_category_lines=True)
    for position, (name, amount) in enumerate((("salary", "25"), ("groceries", "15"))):
        session.add(TransactionCategoryLine(
            workspace_id=test_workspace.id, transaction_id=credit.id,
            category_id=month[name].id, amount=Decimal(amount), position=position,
        ))
    await session.commit()

    for type_, part, total in (("income", 25.0, 1075.0), ("expense", 15.0, 55.0)):
        listed = (await client.get(
            "/api/transactions", headers=auth_headers, params={"type": type_, "user_pnl_only": True},
        )).json()
        row = next(item for item in listed["items"] if item["id"] == str(credit.id))
        assert float(row["matched_amount"]) == part
        assert listed["summary"][type_] == pytest.approx(total)


@pytest.mark.asyncio
async def test_a_projected_refund_says_it_counts_in_expenses(
    session, test_user, test_account, test_workspace, month
):
    from app.models.recurring_transaction import RecurringTransaction

    for type_, category in (("credit", "groceries"), ("credit", "salary"), ("debit", "groceries")):
        session.add(RecurringTransaction(
            user_id=test_user.id, workspace_id=test_workspace.id, account_id=test_account.id,
            description=f"{type_} {category}", amount=Decimal("10"), currency=test_account.currency,
            type=type_, frequency="monthly", start_date=app_today(), next_occurrence=app_today(),
            category_id=month[category].id,
        ))
    await session.commit()

    projected = await dashboard_service.get_projected_transactions(
        session, test_workspace.id, test_user.id
    )

    assert {p.description: p.pnl_direction for p in projected} == {
        "credit groceries": "expense", "credit salary": "income", "debit groceries": "expense",
    }


@pytest.mark.asyncio
async def test_an_old_configuration_backup_keeps_the_flags_the_workspace_has(
    session, test_user, test_workspace, month
):
    """It holds no transactions, so it cannot tell that the credits the
    workspace keeps in Freelance are income, or that Groceries was marked."""
    from app.services import backup_service

    freelance = Category(user_id=test_user.id, workspace_id=test_workspace.id,
                         name="Freelance", icon="x", color="#000000", is_income=True)
    session.add(freelance)
    await session.commit()
    archive = await _archive_without_the_flag(
        session, test_workspace, backup_service.BackupContent.configuration
    )
    freelance.name = "Renamed since"
    await session.commit()

    await backup_service.restore_backup_bytes(
        session, data=archive, target_user_id=test_user.id, current_workspace=test_workspace,
        content=backup_service.BackupContent.configuration,
        mode=backup_service.BackupRestoreMode.current_workspace, confirmation="RESTORE",
    )

    rows = await session.execute(
        select(Category.name, Category.is_income).where(Category.workspace_id == test_workspace.id)
    )
    assert dict(rows.tuples().all()) == {"Salary": True, "Groceries": False, "Freelance": True}


async def _split_credit(session, month, amounts, **extra):
    """A credit split over (category, amount) lines, in a month left with
    nothing else in it."""
    from app.models.transaction_category_line import TransactionCategoryLine

    template = (await session.execute(select(Transaction).limit(1))).scalar_one()
    scope = {
        "user_id": template.user_id, "workspace_id": template.workspace_id,
        "account_id": template.account_id,
    }
    for row in (await session.execute(select(Transaction))).scalars():
        await session.delete(row)
    tx = Transaction(
        id=uuid.uuid4(), **scope, description="Split credit",
        amount=sum((Decimal(amount) for _, amount in amounts), Decimal("0")), type="credit",
        source="manual", has_category_lines=True, **{"date": MONTH, "currency": "BRL", **extra},
    )
    session.add(tx)
    await session.flush()
    for position, (name, amount) in enumerate(amounts):
        session.add(TransactionCategoryLine(
            workspace_id=tx.workspace_id, transaction_id=tx.id, category_id=month[name].id,
            amount=Decimal(amount), position=position,
        ))
    await session.flush()
    await session.refresh(tx, ["category_lines"])
    return tx


@pytest.mark.asyncio
async def test_a_pending_split_credit_adds_up_to_its_converted_amount(
    session, test_user, test_workspace, month
):
    """100.01 in two halves is 50.01 and 50.00, not 50.01 twice."""
    await _split_credit(
        session, month, [("salary", "10"), ("groceries", "10")],
        currency="USD", amount_primary=Decimal("100.01"), status="pending",
    )
    await session.commit()

    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)
    [trend] = await dashboard_service.get_monthly_trend(
        session, test_workspace.id, test_user.id, months=1
    )

    assert summary.projected_income_primary - summary.projected_expenses_primary == pytest.approx(100.01)
    assert trend.income - trend.expenses == pytest.approx(100.01)


@pytest.mark.asyncio
async def test_a_pending_split_credit_counts_the_cents_it_will_once_posted(
    session, test_user, test_workspace, month
):
    """1.00 over three equal lines is 0.33, 0.34 and 0.33, so the middle one's
    side of it is 0.34, not a rounded third."""
    credit = await _split_credit(
        session, month, [("salary", "1"), ("groceries", "1"), ("salary", "1")],
        currency="USD", amount_primary=Decimal("1.00"), status="pending",
    )
    await session.commit()
    pending = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)
    credit.status = "posted"
    await session.commit()
    posted = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)

    assert (posted.monthly_income_primary, posted.monthly_expenses_primary) == (0.66, -0.34)
    assert (pending.projected_income_primary, pending.projected_expenses_primary) == (0.66, -0.34)


@pytest.mark.asyncio
@pytest.mark.parametrize("lines, stamp", [
    # 0.09, 0.02 and 0.89.
    ([("salary", "0.93"), ("salary", "0.13"), ("groceries", "8.94")], "1.00"),
    # A line that does not count keeps its place: 0.33 and 0.34, then 0.33 moved.
    ([("salary", "1"), ("groceries", "1"), ("moved", "1")], "1.00"),
    ([("salary", "1"), ("moved", "1"), ("groceries", "1")], "1.00"),
    ([("salary", "0.01"), ("moved", "0.02"), ("salary", "0.01"), ("groceries", "6.02")], "2.02"),
])
async def test_a_split_credit_reimbursed_in_full_leaves_no_cent(
    session, test_user, test_workspace, month, lines, stamp
):
    """The reimbursement takes off the cents the totals read for each line."""
    from app.schemas.reimbursement import ReimbursementAllocationInput
    from app.services import reimbursement_service

    moved = Category(user_id=test_user.id, workspace_id=test_workspace.id, name="Moved",
                     icon="x", color="#000000", treat_as_transfer=True)
    session.add(moved)
    await session.flush()
    credit = await _split_credit(
        session, {**month, "moved": moved}, lines, currency="USD", amount_primary=Decimal(stamp),
    )
    # Last month's, so only the credit is in this one.
    anchor = Transaction(
        id=uuid.uuid4(), user_id=credit.user_id, workspace_id=credit.workspace_id,
        account_id=credit.account_id, description="Trip", amount=credit.amount, currency="USD",
        amount_primary=Decimal(stamp), date=MONTH - timedelta(days=1), type="debit",
        source="manual", category_id=month["groceries"].id,
    )
    session.add(anchor)
    await session.flush()
    await reimbursement_service.replace_allocations(
        session, anchor,
        [ReimbursementAllocationInput(counterpart_id=credit.id, amount=credit.amount)],
    )
    await session.commit()

    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)

    assert summary.monthly_income_primary == pytest.approx(0.0)
    assert summary.monthly_expenses_primary == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_a_budgets_drill_down_reads_the_category_and_the_total_on_the_same_line(
    client, auth_headers, session, test_user, test_account, test_workspace, month
):
    """A credit part Salary (income) and part Groceries (money back) is no
    spending of Salary and no income of Groceries."""
    credit = await _split_credit(session, month, [("salary", "60"), ("groceries", "40")])
    await session.commit()

    async def listed(type_, category):
        items = (await client.get("/api/transactions", headers=auth_headers, params={
            "type": type_, "category_id": str(month[category].id), "user_pnl_only": True,
        })).json()["items"]
        return [(item["id"], float(item["matched_amount"])) for item in items]

    assert await listed("expense", "salary") == []
    assert await listed("income", "groceries") == []
    assert await listed("income", "salary") == [(str(credit.id), 60.0)]
    assert await listed("expense", "groceries") == [(str(credit.id), 40.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["posted", "pending"])
async def test_the_expenses_drill_down_takes_off_what_reimbursements_do(
    client, auth_headers, session, test_user, test_account, test_workspace, month, status
):
    """The month's refund of 30 pays back 20 of last month's trip, and a
    dinner of 50 was paid back 15 by a friend: the rows less their parts add
    up to the card, whole or by category."""
    from app.schemas.reimbursement import ReimbursementAllocationInput
    from app.services import reimbursement_service

    groceries = month["groceries"].id
    refund = await session.scalar(select(Transaction).where(Transaction.amount == Decimal("30")))
    refund.status = status
    trip = await _row(session, test_user, test_account, "200", "debit", groceries)
    trip.date = trip.effective_date = MONTH - timedelta(days=1)
    dinner = await _row(session, test_user, test_account, "50", "debit", groceries, status=status)
    friend = await _row(session, test_user, test_account, "15", "credit", None)
    for anchor, counterpart, amount in ((trip, refund, "20"), (dinner, friend, "15")):
        await reimbursement_service.replace_allocations(
            session, anchor,
            [ReimbursementAllocationInput(counterpart_id=counterpart.id, amount=Decimal(amount))],
        )
    for row in (await session.execute(select(Transaction))).scalars():
        row.amount_primary = row.amount
    await session.commit()

    async def total(**params):
        items = (await client.get("/api/transactions", headers=auth_headers, params={
            "user_pnl_only": True, "from": MONTH.isoformat(), **params,
        })).json()["items"]
        taken = {i["id"]: float(i["reimbursed_part"]) for i in items if i["reimbursed_part"]}
        signed = {
            i["id"]: (float(i["amount"]) - taken.get(i["id"], 0.0))
            * (-1 if params["type"] == "expense" and i["type"] == "credit" else 1)
            for i in items
        }
        return sum(signed.values()), taken

    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)
    # 100 + (50 - 15) - (30 - 20).
    assert summary.projected_expenses_primary == pytest.approx(125.0)
    for extra in ({}, {"category_id": str(groceries)}):
        spent, taken = await total(type="expense", **extra)
        assert spent == pytest.approx(summary.projected_expenses_primary)
        assert taken == {str(refund.id): 20.0, str(dinner.id): 15.0}
    earned, taken = await total(type="income")
    assert earned == pytest.approx(summary.projected_income_primary)
    assert taken == {str(friend.id): 15.0}


async def _panel(client, auth_headers, type_, **params):
    """What a drill-down adds up to in primary, and its rows."""
    items = (await client.get("/api/transactions", headers=auth_headers, params={
        "type": type_, "user_pnl_only": True, "from": MONTH.isoformat(),
        "to": (MONTH + timedelta(days=31)).replace(day=1).isoformat(), **params,
    })).json()["items"]
    total = Decimal("0")
    for item in items:
        part = item["matched_amount_primary"] if item["matched_amount"] is not None else item["amount_primary"]
        part = item["amount"] if part is None else part
        left = abs(Decimal(str(part))) - Decimal(str(item["reimbursed_part_primary"] or 0))
        credit = (item["type"] == "credit") != item["reimbursement_excess"]
        total += -left if type_ == "expense" and credit else left
    return float(total), {item["id"]: item for item in items}


@pytest.mark.asyncio
async def test_the_income_panel_lists_the_excess_of_an_overpaid_expense(
    client, auth_headers, session, test_user, test_account, test_workspace, month
):
    """A gift of 100 paid back 150 is 50 of income, the dashboard's way."""
    from app.schemas.reimbursement import ReimbursementAllocationInput
    from app.services import reimbursement_service

    gift = await _row(session, test_user, test_account, "100", "debit", month["groceries"].id)
    payback = await _row(session, test_user, test_account, "150", "credit", month["salary"].id)
    await reimbursement_service.replace_allocations(
        session, gift,
        [ReimbursementAllocationInput(counterpart_id=payback.id, amount=Decimal("150"))],
    )
    for row in (await session.execute(select(Transaction))).scalars():
        row.amount_primary = row.amount
    await session.commit()
    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)

    income, rows = await _panel(client, auth_headers, "income")
    assert income == pytest.approx(summary.monthly_income_primary)
    assert float(rows[str(gift.id)]["matched_amount"]) == 50.0
    assert rows[str(gift.id)]["reimbursement_excess"] is True
    expenses, rows = await _panel(client, auth_headers, "expense")
    assert expenses == pytest.approx(summary.monthly_expenses_primary)
    assert rows[str(gift.id)]["reimbursement_excess"] is False

    # Picked accounts count full amounts, so the gift is no income of theirs.
    _, rows = await _panel(client, auth_headers, "income", account_ids=str(test_account.id))
    assert str(gift.id) not in rows


async def _pay_back(session, anchor, counterpart):
    """Link the whole counterpart to the anchor, with every row stamped."""
    from app.schemas.reimbursement import ReimbursementAllocationInput
    from app.services import reimbursement_service

    await reimbursement_service.replace_allocations(
        session, anchor,
        [ReimbursementAllocationInput(counterpart_id=counterpart.id, amount=counterpart.amount)],
    )
    for row in (await session.execute(select(Transaction))).scalars():
        row.amount_primary = row.amount if row.amount_primary is None else row.amount_primary
    await session.commit()


@pytest.mark.asyncio
async def test_the_income_panel_finds_an_excess_there_only_is_in_primary(
    client, auth_headers, session, test_user, test_account, test_workspace, month
):
    """EUR 150 stamped 120, paid back USD 130: 10 of income, though 130 is
    less than 150 in figures."""
    trip = await _row(session, test_user, test_account, "150", "debit", month["groceries"].id)
    payback = await _row(session, test_user, test_account, "130", "credit", month["salary"].id)
    trip.currency, trip.amount_primary = "EUR", Decimal("120")
    payback.currency, payback.amount_primary = "USD", Decimal("130")
    await session.flush()
    await _pay_back(session, trip, payback)
    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)

    income, rows = await _panel(client, auth_headers, "income")
    assert income == pytest.approx(summary.monthly_income_primary)
    assert float(rows[str(trip.id)]["matched_amount_primary"]) == 10.0


@pytest.mark.asyncio
async def test_the_expenses_panel_keeps_the_excess_of_a_money_back_credit(
    client, auth_headers, session, test_user, test_account, test_workspace, month
):
    """A refund of 100 in Groceries that 150 was paid out of is 50 spent."""
    refund = await _row(session, test_user, test_account, "100", "credit", month["groceries"].id)
    paid_out = await _row(session, test_user, test_account, "150", "debit", month["groceries"].id)
    await _pay_back(session, refund, paid_out)
    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)

    for extra in ({}, {"category_id": str(month["groceries"].id)}):
        spent, rows = await _panel(client, auth_headers, "expense", **extra)
        assert spent == pytest.approx(summary.monthly_expenses_primary)
        assert float(rows[str(refund.id)]["matched_amount"]) == 50.0
        assert rows[str(refund.id)]["reimbursed_part"] is None


@pytest.mark.asyncio
async def test_an_excess_lists_only_in_the_category_that_has_it(
    client, auth_headers, session, test_user, test_account, test_workspace, month
):
    from app.models.transaction_category_line import TransactionCategoryLine

    trip = await _row(session, test_user, test_account, "100", "debit", None)
    trip.has_category_lines = True
    for position, (name, amount) in enumerate((("groceries", "99.99"), ("salary", "0.01"))):
        session.add(TransactionCategoryLine(
            workspace_id=test_workspace.id, transaction_id=trip.id, category_id=month[name].id,
            amount=Decimal(amount), position=position,
        ))
    payback = await _row(session, test_user, test_account, "100.01", "credit", None)
    await session.flush()
    await _pay_back(session, trip, payback)

    listed = {}
    for name in ("groceries", "salary"):
        _, rows = await _panel(client, auth_headers, "income", category_id=str(month[name].id))
        listed[name] = float(rows[str(trip.id)]["matched_amount"]) if str(trip.id) in rows else None
    assert listed == {"groceries": 0.01, "salary": None}


@pytest.mark.asyncio
async def test_a_reimbursement_in_another_currency_reads_in_the_rows_own(
    client, auth_headers, session, test_user, test_account, test_workspace, month
):
    """EUR 100 stamped 120, reimbursed by USD 100 stamped 100: EUR 83.33 off."""
    from app.schemas.reimbursement import ReimbursementAllocationInput
    from app.services import reimbursement_service

    trip = await _row(session, test_user, test_account, "100", "debit", month["groceries"].id)
    payback = await _row(session, test_user, test_account, "100", "credit", None)
    trip.currency, trip.amount_primary = "EUR", Decimal("120")
    payback.currency, payback.amount_primary = "USD", Decimal("100")
    await session.flush()
    await reimbursement_service.replace_allocations(
        session, trip,
        [ReimbursementAllocationInput(counterpart_id=payback.id, amount=Decimal("100"))],
    )
    await session.commit()

    _, rows = await _panel(client, auth_headers, "expense")
    row = rows[str(trip.id)]
    assert (float(row["reimbursed_part"]), float(row["reimbursed_part_primary"])) == (83.33, 100.0)


@pytest.mark.asyncio
async def test_a_settled_split_credit_lists_what_is_left_of_each_line(
    client, auth_headers, session, test_user, test_account, test_workspace, month
):
    """100 split 60 salary and 40 groceries, 50 of it settled: 30 and 20."""
    credit = await _split_credit(
        session, month, [("salary", "60"), ("groceries", "40")], amount_primary=Decimal("100"),
    )
    await _settle(session, test_workspace, test_account, credit, "50")
    await session.commit()
    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)

    assert (summary.monthly_income_primary, summary.monthly_expenses_primary) == (30.0, -20.0)
    assert (await _panel(client, auth_headers, "income"))[0] == 30.0
    assert (await _panel(client, auth_headers, "expense"))[0] == -20.0
    groceries = str(month["groceries"].id)
    assert (await _panel(client, auth_headers, "expense", category_id=groceries))[0] == -20.0


@pytest.mark.asyncio
@pytest.mark.parametrize("lines, reimbursed, stamp, expected", [
    # 24.97 left, split again, would be 18.72 and -6.25.
    ([("salary", "25"), ("groceries", "25"), ("salary", "50")], "75.03", None, (18.73, -6.24)),
    ([("groceries", "0.01"), ("salary", "0.03")], "0.02", None, (0.02, 0.0)),
    # Half a cent to the first line, which its cut ratio would miss.
    ([("salary", "0.01"), ("groceries", "0.27")], "0.14", None, (0.0, -0.14)),
    # Only the lines that count give anything back.
    ([("salary", "25"), ("moved", "25"), ("groceries", "50")], "33.33", None, (16.67, -33.33)),
    ([("salary", "1"), ("moved", "1"), ("groceries", "1")], "3", None, (0.0, 0.0)),
    # Worth 0.01, 0.00 and 0.01: the line with nothing gives nothing back.
    ([("groceries", "1"), ("salary", "1"), ("groceries", "1")], "2", "0.02", (0.0, -0.01)),
    ([("groceries", "0.01"), ("groceries", "0.04"), ("salary", "0.01"), ("groceries", "0.06")],
     "0.04", "0.02", (0.0, -0.01)),
])
async def test_a_partly_reimbursed_split_credit_counts_the_same_once_posted(
    session, test_user, test_workspace, month, lines, reimbursed, stamp, expected
):
    from app.schemas.reimbursement import ReimbursementAllocationInput
    from app.services import reimbursement_service

    moved = Category(user_id=test_user.id, workspace_id=test_workspace.id, name="Moved",
                     icon="x", color="#000000", treat_as_transfer=True)
    session.add(moved)
    await session.flush()
    credit = await _split_credit(session, {**month, "moved": moved}, lines, currency="USD")
    credit.amount_primary = Decimal(stamp) if stamp else credit.amount
    # Last month's, so only the credit is in this one.
    anchor = Transaction(
        id=uuid.uuid4(), user_id=credit.user_id, workspace_id=credit.workspace_id,
        account_id=credit.account_id, description="Trip", amount=credit.amount, currency="USD",
        amount_primary=credit.amount_primary, date=MONTH - timedelta(days=1), type="debit",
        source="manual", category_id=month["groceries"].id,
    )
    session.add(anchor)
    await session.flush()
    await reimbursement_service.replace_allocations(
        session, anchor,
        [ReimbursementAllocationInput(counterpart_id=credit.id, amount=Decimal(reimbursed))],
    )
    await session.commit()

    posted = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)
    credit.status = "pending"
    await session.commit()
    pending = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)
    [trend] = await dashboard_service.get_monthly_trend(
        session, test_workspace.id, test_user.id, months=1
    )

    assert (posted.monthly_income_primary, posted.monthly_expenses_primary) == pytest.approx(expected)
    assert (pending.projected_income_primary, pending.projected_expenses_primary) == pytest.approx(expected)
    assert (trend.income, trend.expenses) == pytest.approx(expected)


@pytest.mark.asyncio
async def test_a_shared_split_credit_counts_the_same_once_posted(
    session, test_user, test_workspace, month
):
    """A friend's 75.03 comes off every line, the one that does not count too."""
    from app.models.group import Group, GroupMember
    from app.models.transaction_split import TransactionSplit

    moved = Category(user_id=test_user.id, workspace_id=test_workspace.id, name="Moved",
                     icon="x", color="#000000", treat_as_transfer=True)
    session.add(moved)
    await session.flush()
    credit = await _split_credit(
        session, {**month, "moved": moved},
        [("salary", "25"), ("moved", "25"), ("groceries", "50")], currency="USD",
    )
    credit.amount_primary = credit.amount
    group = Group(user_id=test_user.id, workspace_id=test_workspace.id, name="Trip", default_currency="USD")
    session.add(group)
    await session.flush()
    members = [
        GroupMember(group_id=group.id, workspace_id=test_workspace.id, name=name, is_self=me)
        for name, me in (("Me", True), ("Friend", False))
    ]
    session.add_all(members)
    await session.flush()
    for member, share in zip(members, ("24.97", "75.03")):
        session.add(TransactionSplit(
            workspace_id=test_workspace.id, transaction_id=credit.id, group_member_id=member.id,
            share_amount=Decimal(share), share_type="exact",
        ))
    await session.commit()

    posted = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)
    credit.status = "pending"
    await session.commit()
    pending = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)

    expected = pytest.approx((6.24, -12.49))
    assert (posted.monthly_income_primary, posted.monthly_expenses_primary) == expected
    assert (pending.projected_income_primary, pending.projected_expenses_primary) == expected
