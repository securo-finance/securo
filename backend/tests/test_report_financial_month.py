"""Reports group by the workspace's financial month (ADR 0105)."""
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from app.models.transaction import Transaction
from app.services import financial_month as fm
from app.services import report_service

DAY21 = fm.FinancialMonthRule("fixed_day", 21, False)


def test_presets_start_on_a_financial_month_start():
    today = date(2026, 10, 25)  # financial month 2026-11 (21 Oct - 20 Nov)
    start = report_service._report_start_date(today, 1, rule=DAY21)
    assert start == date(2026, 9, 21)  # 2026-10
    ytd = report_service._report_start_date(today, 12, period="ytd", rule=DAY21)
    assert ytd == date(2025, 12, 21)  # 2026-01
    april = report_service._report_start_date(
        today, 12, period="ytd", financial_year_start_month=4, rule=DAY21
    )
    assert april == date(2026, 3, 21)  # 2026-04


def test_monthly_and_yearly_points_are_named_by_key():
    points = report_service._date_points(date(2026, 9, 21), date(2026, 11, 5), "monthly", DAY21)
    assert points == [date(2026, 10, 20), date(2026, 11, 5)]
    assert [report_service._format_date_label(p, "monthly", DAY21) for p in points] == [
        "2026-10",
        "2026-11",
    ]
    assert report_service._format_date_label(date(2026, 12, 21), "yearly", DAY21) == "2027"


def test_yearly_points_survive_a_leap_day_start():
    rule = fm.FinancialMonthRule("fixed_day", 31, False)
    points = report_service._date_points(date(2028, 2, 29), date(2030, 3, 1), "yearly", rule)
    assert points == [date(2028, 12, 30), date(2029, 12, 30), date(2030, 3, 1)]


@pytest.mark.parametrize("start", [date(2022, 12, 30), date(2021, 12, 31), date(2023, 6, 15)])
def test_yearly_points_name_each_financial_year_once(start):
    # Day 1 shifted off weekends: the 2023 year runs 2022-12-30 to 2023-12-31.
    rule = fm.FinancialMonthRule("fixed_day", 1, True)
    end = date(2025, 12, 31)

    points = report_service._date_points(start, end, "yearly", rule)

    labels = [report_service._format_date_label(p, "yearly", rule) for p in points]
    first, last = (int(report_service._format_date_label(d, "yearly", rule)) for d in (start, end))
    assert labels == [str(year) for year in range(first, last + 1)]


async def _row(session, user, account, day: date, amount: str, kind: str = "debit"):
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=account.id,
            description="row",
            amount=Decimal(amount),
            date=day,
            type=kind,
            source="manual",
            currency=account.currency,
            created_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()


@pytest.mark.asyncio
async def test_income_expenses_buckets_by_financial_month_and_year(
    client, auth_headers, session, test_user, test_workspace, test_account, monkeypatch
):
    monkeypatch.setattr(report_service, "app_today", lambda: date(2026, 12, 25))
    await _row(session, test_user, test_account, date(2026, 9, 20), "100")  # 2026-09
    await _row(session, test_user, test_account, date(2026, 9, 21), "30")  # 2026-10
    await _row(session, test_user, test_account, date(2026, 10, 20), "20")  # 2026-10
    await _row(session, test_user, test_account, date(2026, 12, 21), "7")  # 2027-01
    resp = await client.patch(
        f"/api/workspaces/{test_workspace.id}",
        headers=auth_headers,
        json={"financial_month_mode": "fixed_day", "financial_month_day": 21},
    )
    assert resp.status_code == 200, resp.text

    resp = await client.get(
        "/api/reports/income-expenses",
        params={"months": 6, "interval": "monthly"},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    spent = {p["date"]: p["breakdowns"]["expenses"] for p in resp.json()["trend"]}
    assert spent["2026-09"] == 100.0
    assert spent["2026-10"] == 50.0
    assert spent["2027-01"] == 7.0

    resp = await client.get(
        "/api/reports/income-expenses",
        params={"months": 6, "interval": "yearly"},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    spent = {p["date"]: p["breakdowns"]["expenses"] for p in resp.json()["trend"]}
    assert spent == {"2026": 150.0, "2027": 7.0}

    for path in ("net-worth", "cash-flow"):
        resp = await client.get(
            f"/api/reports/{path}", params={"interval": "monthly"}, headers=auth_headers
        )
        assert resp.status_code == 200, resp.text
        labels = [p["date"] for p in resp.json()["trend"]]
        assert labels == sorted(set(labels))
        assert "2027-01" in labels
        if path == "cash-flow":
            # A calendar month would start the projection one key earlier.
            assert labels[0] == "2026-12"
