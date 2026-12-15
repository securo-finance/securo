"""The views outside the dashboard net money back too (#1177, ADR 0086): the
transaction calendar, the recurring month summary, the accountant export, the
plugin reports and the assistant's totals agree with the dashboard on what is
income and what is spending.
"""

import io
import uuid
import zipfile
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.app_clock import app_today
from app.models.category import Category
from app.models.group import Group, GroupMember
from app.models.recurring_transaction import RecurringTransaction
from app.models.recurring_transaction_category_line import RecurringTransactionCategoryLine
from app.models.transaction import Transaction
from app.models.transaction_category_line import TransactionCategoryLine
from app.models.transaction_split import TransactionSplit
from app.services import plugin_report_service
from mcp_server.auth import CallContext
from mcp_server.tools.aggregate import aggregate
from mcp_server.tools.categories import list_categories
from tests.test_category_income_flag import MONTH, month  # noqa: F401


async def _split_credit(session, month, workspace, account, user):  # noqa: F811
    """A deposit of 40: 25 of salary and 15 back on groceries."""
    credit = Transaction(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, account_id=account.id,
        description="Split", amount=Decimal("40"), currency=account.currency, date=MONTH,
        type="credit", source="manual", has_category_lines=True,
    )
    session.add(credit)
    await session.flush()
    for position, (name, amount) in enumerate((("salary", "25"), ("groceries", "15"))):
        session.add(TransactionCategoryLine(
            workspace_id=workspace.id, transaction_id=credit.id,
            category_id=month[name].id, amount=Decimal(amount), position=position,
        ))
    await session.commit()


@pytest.mark.asyncio
async def test_calendar_nets_the_refund(client, auth_headers, session, test_user, test_workspace, test_account, month):  # noqa: F811
    await _split_credit(session, month, test_workspace, test_account, test_user)
    data = (await client.get(
        "/api/transactions/calendar", headers=auth_headers, params={"month": MONTH.isoformat()},
    )).json()

    day = next(d for d in data["days"] if d["date"] == MONTH.isoformat())
    assert (day["income"], day["expense"]) == (pytest.approx(1075), pytest.approx(55))
    assert (day["actual_income"], day["actual_expense"]) == (pytest.approx(1075), pytest.approx(55))


async def _recurring_credits(session, month, workspace, account, user, start):  # noqa: F811
    for description, category, lines in (
        ("Cashback", "groceries", ()),
        ("Salary", "salary", ()),
        ("Mixed", None, (("salary", "6"), ("groceries", "4"))),
    ):
        rec = RecurringTransaction(
            user_id=user.id, workspace_id=workspace.id, account_id=account.id,
            description=description, amount=Decimal("10"), currency=account.currency,
            type="credit", frequency="monthly", start_date=start, next_occurrence=start,
            category_id=month[category].id if category else None,
            has_category_lines=bool(lines),
        )
        session.add(rec)
        await session.flush()
        for position, (name, amount) in enumerate(lines):
            session.add(RecurringTransactionCategoryLine(
                workspace_id=workspace.id, recurring_transaction_id=rec.id,
                category_id=month[name].id, amount=Decimal(amount), position=position,
            ))
    await session.commit()


@pytest.mark.asyncio
async def test_calendar_and_recurring_summary_net_a_projected_refund(
    client, auth_headers, session, test_user, test_workspace, test_account, month,  # noqa: F811
):
    start = (MONTH + timedelta(days=62)).replace(day=10)
    await _recurring_credits(session, month, test_workspace, test_account, test_user, start)

    params = {"month": start.replace(day=1).isoformat()}
    days = (await client.get("/api/transactions/calendar", headers=auth_headers, params=params)).json()["days"]
    day = next(d for d in days if d["date"] == start.isoformat())
    assert (day["projected_income"], day["projected_expense"]) == (pytest.approx(16), pytest.approx(-14))

    summary = (await client.get("/api/recurring-transactions/summary", headers=auth_headers, params=params)).json()
    assert (float(summary["income"]), float(summary["expenses"]), float(summary["net"])) == (16, -14, 30)


@pytest.mark.asyncio
@pytest.mark.parametrize("type_, lines, rate, times, income, expenses", [
    # 10.00 at 1.005 is 10.05: two halves rounded apart would lose a cent.
    ("credit", (("salary", "5"), ("groceries", "5")), "1.005", 1, "5.03", "-5.02"),
    # Stamped 1.21 and 0.05, and the lines read from that: 1.00 and 0.05 unrounded.
    ("debit", (("groceries", "1.00"), ("moved", "0.22")), "0.995", 1, "0.00", "0.99"),
    ("debit", (("groceries", "0.06"), ("moved", "0.01")), "0.75", 1, "0.00", "0.04"),
    # Each occurrence is stamped on its own: 0.04 twice, not 0.09 of 0.11.
    ("debit", (("groceries", "0.06"), ("moved", "0.01")), "0.75", 2, "0.00", "0.08"),
])
async def test_recurring_summary_reads_a_split_template_by_line(
    client, auth_headers, session, test_user, test_workspace, test_account, month, monkeypatch,  # noqa: F811
    type_, lines, rate, times, income, expenses,
):
    from app.services import recurring_transaction_service

    async def convert(*_args, **_kwargs):
        return Decimal(rate), Decimal(rate)

    monkeypatch.setattr(recurring_transaction_service, "convert_or_none", convert)
    moved = Category(user_id=test_user.id, workspace_id=test_workspace.id, name="Moved",
                     icon="x", color="#000000", treat_as_transfer=True)
    session.add(moved)
    await session.flush()
    categories = {**month, "moved": moved}
    start = (MONTH + timedelta(days=62)).replace(day=10)
    rec = RecurringTransaction(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=test_account.id,
        description="Mixed", amount=sum(Decimal(amount) for _, amount in lines), currency="JPY", type=type_,
        frequency="weekly", start_date=start, next_occurrence=start,
        end_date=start + timedelta(days=7 * (times - 1)), has_category_lines=True,
    )
    session.add(rec)
    await session.flush()
    for position, (name, amount) in enumerate(lines):
        session.add(RecurringTransactionCategoryLine(
            workspace_id=test_workspace.id, recurring_transaction_id=rec.id,
            category_id=categories[name].id, amount=Decimal(amount), position=position,
        ))
    await session.commit()

    summary = (await client.get(
        "/api/recurring-transactions/summary", headers=auth_headers,
        params={"month": start.replace(day=1).isoformat()},
    )).json()

    assert (Decimal(str(summary["income"])), Decimal(str(summary["expenses"]))) == (Decimal(income), Decimal(expenses))


@pytest.mark.asyncio
async def test_calendar_nets_a_pending_refund(client, auth_headers, session, test_user, test_workspace, test_account, month):  # noqa: F811
    later = (MONTH + timedelta(days=62)).replace(day=10)
    session.add(Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, account_id=test_account.id,
        description="Refund", amount=Decimal("30"), currency=test_account.currency, date=later,
        type="credit", source="manual", status="pending", category_id=month["groceries"].id,
    ))
    await session.commit()
    days = (await client.get(
        "/api/transactions/calendar", headers=auth_headers, params={"month": later.replace(day=1).isoformat()},
    )).json()["days"]

    day = next(d for d in days if d["date"] == later.isoformat())
    assert (day["projected_income"], day["projected_expense"]) == (0, pytest.approx(-30))


@pytest.mark.asyncio
async def test_accountant_export_nets_the_refund(client, auth_headers, session, test_user, test_workspace, test_account, month):  # noqa: F811
    await _split_credit(session, month, test_workspace, test_account, test_user)
    test_workspace.kind = "business"
    await session.commit()
    response = await client.get(
        "/api/export/accountant", headers=auth_headers,
        params={"start_date": MONTH.isoformat(), "end_date": app_today().isoformat()},
    )
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        lines = archive.read("profit-and-loss.csv").decode("utf-8-sig").splitlines()

    assert [line.split(";")[:3] for line in lines[1:]] == [
        ["income", "Salary", "1025,00"],
        ["income", "Uncategorized", "50,00"],
        ["expense", "Groceries", "55,00"],
        ["result", "", "1020,00"],
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("group_by", ["category", "month", "payee"])
async def test_plugin_reports_net_the_refund(session, test_user, test_workspace, test_account, month, group_by):  # noqa: F811
    # Back from someone never paid: no row of its own, still off the total.
    session.add(Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, account_id=test_account.id,
        description="Refund", amount=Decimal("5"), currency=test_account.currency, date=MONTH,
        type="credit", source="manual", payee="Someone", category_id=month["groceries"].id,
    ))
    await session.commit()
    manifest = SimpleNamespace(id="x/y")
    totals = {}
    for measure in ("income", "expenses", "net"):
        report = SimpleNamespace(
            key="k", measure=measure, group_by=group_by, categories=[], limit=10, chart="table",
        )
        totals[measure] = (await plugin_report_service.run_report(
            session, test_workspace.id, test_user.id, manifest, report, MONTH, app_today(),  # ty: ignore[invalid-argument-type]
        )).total

    assert totals == {"income": 1050, "expenses": 65, "net": 985}


@pytest.mark.asyncio
async def test_plugin_report_counts_the_viewers_share_of_a_refund(session, test_user, test_workspace, test_account, month):  # noqa: F811
    group = Group(user_id=test_user.id, workspace_id=test_workspace.id, name="Home")
    session.add(group)
    await session.flush()
    me = GroupMember(group_id=group.id, name="Me", is_self=True, linked_user_id=test_user.id)
    other = GroupMember(group_id=group.id, name="Other")
    refund = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, account_id=test_account.id,
        description="Shared refund", amount=Decimal("20"), currency=test_account.currency, date=MONTH,
        type="credit", source="manual", category_id=month["groceries"].id,
    )
    session.add_all([me, other, refund])
    await session.flush()
    for member in (me, other):
        session.add(TransactionSplit(
            workspace_id=test_workspace.id, transaction_id=refund.id, group_member_id=member.id, share_amount=Decimal("10"),
        ))
    await session.commit()
    report = SimpleNamespace(key="k", measure="expenses", group_by="category", categories=[], limit=10, chart="table")
    result = await plugin_report_service.run_report(
        session, test_workspace.id, test_user.id, SimpleNamespace(id="x/y"), report, MONTH, app_today(),  # ty: ignore[invalid-argument-type]
    )

    assert result.total == 60  # 100 spent, 30 back and 10 of the shared 20


@pytest.mark.asyncio
async def test_assistant_totals_net_the_refund(session, test_user, test_workspace, test_account, month):  # noqa: F811
    await _split_credit(session, month, test_workspace, test_account, test_user)
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id)

    async def totals(tx_type):
        items = (await aggregate(session=session, ctx=ctx, tx_type=tx_type))["items"]
        return {item["label"]: item["value"] for item in items}

    assert await totals("expense") == {"Groceries": 55}
    assert await totals("income") == {"Salary": 1025, None: 50}

    categories = (await list_categories(session=session, ctx=ctx))["items"]
    assert {c["name"]: c["is_income"] for c in categories if c["name"] in ("Salary", "Groceries")} == {
        "Salary": True, "Groceries": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["posted", "pending", "recurring"])
async def test_calendar_splits_a_credit_in_the_cents_the_totals_read(
    client, auth_headers, session, test_user, test_workspace, test_account, month, kind,  # noqa: F811
):
    # 10.00 JPY stamped 10.05 and split in halves between income and money
    # back: 5.03 and 5.02, not two halves rounded apart (10.04 or 10.06 net).
    day_ = MONTH if kind == "posted" else (MONTH + timedelta(days=62)).replace(day=10)
    lines = (("salary", "5"), ("groceries", "5"))
    common = dict(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=test_account.id,
        description="Mixed", amount=Decimal("10"), currency="JPY", type="credit",
        amount_primary=Decimal("10.05"), has_category_lines=True,
    )
    if kind == "recurring":
        row = RecurringTransaction(
            **common, frequency="monthly", start_date=day_, next_occurrence=day_,
        )
        line_model, key = RecurringTransactionCategoryLine, "recurring_transaction_id"
    else:
        row = Transaction(
            id=uuid.uuid4(), **common, date=day_, source="manual",
            status="pending" if kind == "pending" else "posted",
        )
        line_model, key = TransactionCategoryLine, "transaction_id"
    session.add(row)
    await session.flush()
    for position, (name, amount) in enumerate(lines):
        session.add(line_model(
            workspace_id=test_workspace.id, category_id=month[name].id,
            amount=Decimal(amount), position=position, **{key: row.id},
        ))
    await session.commit()

    days = (await client.get(
        "/api/transactions/calendar", headers=auth_headers, params={"month": day_.replace(day=1).isoformat()},
    )).json()["days"]
    day = next(d for d in days if d["date"] == day_.isoformat())
    prefix = "actual" if kind == "posted" else "projected"
    base_income = 1050 if kind == "posted" else 0
    base_expense = 70 if kind == "posted" else 0
    income = round(day[f"{prefix}_income"] - base_income, 2)
    expense = round(day[f"{prefix}_expense"] - base_expense, 2)
    assert (income, expense) == (5.03, -5.02)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["posted", "pending"])
async def test_calendar_nets_a_reimbursed_split_credit_in_the_posted_cents(
    client, auth_headers, session, test_user, test_workspace, test_account, month, kind,  # noqa: F811
):
    # The same row, 10.00 JPY stamped 10.05 in halves, with 5 JPY of it
    # reimbursed (5.025 at the same rate): each line keeps its own cents less
    # its cents of the reimbursement (5.03 - 2.52 and 5.02 - 2.51), pending as
    # once posted, not the 5.025 left split again (2.52 and 2.51).
    from app.schemas.reimbursement import ReimbursementAllocationInput
    from app.services import reimbursement_service

    day_ = MONTH if kind == "posted" else (MONTH + timedelta(days=62)).replace(day=10)
    status = "pending" if kind == "pending" else "posted"
    common = dict(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=test_account.id,
        currency="JPY", source="manual", status=status,
    )
    row = Transaction(
        id=uuid.uuid4(), **common, description="Mixed", amount=Decimal("10"), type="credit",
        amount_primary=Decimal("10.05"), has_category_lines=True, date=day_,
    )
    back = Transaction(
        id=uuid.uuid4(), **common, description="Back", amount=Decimal("10"), type="debit",
        amount_primary=Decimal("10.05"), category_id=month["groceries"].id,
        date=day_ + timedelta(days=1),
    )
    session.add_all([row, back])
    await session.flush()
    for position, name in enumerate(("salary", "groceries")):
        session.add(TransactionCategoryLine(
            workspace_id=test_workspace.id, category_id=month[name].id,
            amount=Decimal("5"), position=position, transaction_id=row.id,
        ))
    await session.commit()
    await session.refresh(row, ["category_lines"])
    await reimbursement_service.replace_allocations(
        session, row, [ReimbursementAllocationInput(counterpart_id=back.id, amount=Decimal("5"))],
    )
    await session.commit()

    days = (await client.get(
        "/api/transactions/calendar", headers=auth_headers, params={"month": day_.replace(day=1).isoformat()},
    )).json()["days"]
    day = next(d for d in days if d["date"] == day_.isoformat())
    prefix = "actual" if kind == "posted" else "projected"
    base_income = 1050 if kind == "posted" else 0
    base_expense = 70 if kind == "posted" else 0
    income = round(day[f"{prefix}_income"] - base_income, 2)
    expense = round(day[f"{prefix}_expense"] - base_expense, 2)
    assert (income, expense) == (2.51, -2.51)


@pytest.mark.asyncio
async def test_calendar_pending_reimbursement_takes_no_more_than_the_lines_count(
    client, auth_headers, session, test_user, test_workspace, test_account, month,  # noqa: F811
):
    from app.schemas.reimbursement import ReimbursementAllocationInput
    from app.services import reimbursement_service

    moved = Category(user_id=test_user.id, workspace_id=test_workspace.id, name="Moved",
                     icon="x", color="#000000", treat_as_transfer=True)
    session.add(moved)
    day_ = (MONTH + timedelta(days=62)).replace(day=10)
    common = dict(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=test_account.id,
        currency="JPY", source="manual", status="pending", amount_primary=Decimal("0.02"),
    )
    row = Transaction(
        id=uuid.uuid4(), **common, description="Mixed", amount=Decimal("0.30"), type="credit",
        has_category_lines=True, date=day_,
    )
    back = Transaction(
        id=uuid.uuid4(), **common, description="Back", amount=Decimal("0.30"), type="debit",
        category_id=month["groceries"].id, date=day_ + timedelta(days=1),
    )
    session.add_all([row, back])
    await session.flush()
    for position, category in enumerate((moved, month["salary"], moved)):
        session.add(TransactionCategoryLine(
            workspace_id=test_workspace.id, category_id=category.id,
            amount=Decimal("0.10"), position=position, transaction_id=row.id,
        ))
    await session.commit()
    await session.refresh(row, ["category_lines"])
    await reimbursement_service.replace_allocations(
        session, row, [ReimbursementAllocationInput(counterpart_id=back.id, amount=Decimal("0.25"))],
    )
    await session.commit()

    days = (await client.get(
        "/api/transactions/calendar", headers=auth_headers, params={"month": day_.replace(day=1).isoformat()},
    )).json()["days"]
    day = next(d for d in days if d["date"] == day_.isoformat())
    assert round(day["projected_income"], 2) == 0.0
