"""Tests for recurring budgets API."""
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from pydantic_core import PydanticCustomError

from app.models.category import Category
from app.models.workspace import Workspace, WorkspaceMember
from app.schemas.budget import validate_budget_amount


def _current_month_str() -> str:
    return date.today().replace(day=1).isoformat()


def _prev_month_str() -> str:
    first = date.today().replace(day=1)
    prev = (first - timedelta(days=1)).replace(day=1)
    return prev.isoformat()


def _next_month_str() -> str:
    first = date.today().replace(day=1)
    if first.month == 12:
        return first.replace(year=first.year + 1, month=1).isoformat()
    return first.replace(month=first.month + 1).isoformat()


def _month_str(months_offset: int) -> str:
    """Return 1st of month N months from now (negative = past)."""
    d = date.today().replace(day=1)
    for _ in range(abs(months_offset)):
        if months_offset > 0:
            if d.month == 12:
                d = d.replace(year=d.year + 1, month=1)
            else:
                d = d.replace(month=d.month + 1)
        else:
            if d.month == 1:
                d = d.replace(year=d.year - 1, month=12)
            else:
                d = d.replace(month=d.month - 1)
    return d.isoformat()


@pytest.mark.asyncio
async def test_create_budget_defaults_non_recurring(client, auth_headers, test_categories):
    """Creating a budget without is_recurring defaults to false (backward compat)."""
    cat = test_categories[0]
    response = await client.post(
        "/api/budgets",
        json={"category_id": str(cat.id), "amount": 500, "month": _current_month_str()},
        headers=auth_headers,
    )
    assert response.status_code == 201
    data = response.json()
    assert data["is_recurring"] is False
    assert float(data["amount"]) == 500.0


@pytest.mark.asyncio
async def test_create_recurring_budget(client, auth_headers, test_categories):
    """Creating a recurring budget sets is_recurring=true."""
    cat = test_categories[1]
    response = await client.post(
        "/api/budgets",
        json={
            "category_id": str(cat.id),
            "amount": 300,
            "month": _current_month_str(),
            "is_recurring": True,
        },
        headers=auth_headers,
    )
    assert response.status_code == 201
    data = response.json()
    assert data["is_recurring"] is True


@pytest.mark.asyncio
async def test_recurring_budget_appears_in_future_months(client, auth_headers, test_categories):
    """A recurring budget effective from current month should appear in future month listings."""
    cat = test_categories[0]
    # Create recurring budget for current month
    create_resp = await client.post(
        "/api/budgets",
        json={
            "category_id": str(cat.id),
            "amount": 1000,
            "month": _current_month_str(),
            "is_recurring": True,
        },
        headers=auth_headers,
    )
    assert create_resp.status_code == 201

    # Check it appears for next month
    list_resp = await client.get(
        "/api/budgets",
        params={"month": _next_month_str()},
        headers=auth_headers,
    )
    assert list_resp.status_code == 200
    budgets = list_resp.json()
    cat_budgets = [b for b in budgets if b["category_id"] == str(cat.id)]
    assert len(cat_budgets) == 1
    assert float(cat_budgets[0]["amount"]) == 1000.0
    assert cat_budgets[0]["is_recurring"] is True


@pytest.mark.asyncio
async def test_override_wins_over_recurring(client, auth_headers, test_categories):
    """A month-specific override should take priority over a recurring budget."""
    cat = test_categories[1]
    # Create recurring
    await client.post(
        "/api/budgets",
        json={
            "category_id": str(cat.id),
            "amount": 500,
            "month": _current_month_str(),
            "is_recurring": True,
        },
        headers=auth_headers,
    )

    next_month = _next_month_str()

    # Create override for next month
    await client.post(
        "/api/budgets",
        json={
            "category_id": str(cat.id),
            "amount": 750,
            "month": next_month,
            "is_recurring": False,
        },
        headers=auth_headers,
    )

    # List for next month — override should win
    list_resp = await client.get(
        "/api/budgets",
        params={"month": next_month},
        headers=auth_headers,
    )
    budgets = list_resp.json()
    cat_budgets = [b for b in budgets if b["category_id"] == str(cat.id)]
    assert len(cat_budgets) == 1
    assert float(cat_budgets[0]["amount"]) == 750.0
    assert cat_budgets[0]["is_recurring"] is False


@pytest.mark.asyncio
async def test_recurring_not_visible_before_effective_month(client, auth_headers, test_categories):
    """A recurring budget should NOT appear for months before its effective-from month."""
    cat = test_categories[0]
    # Create recurring budget effective from next month
    await client.post(
        "/api/budgets",
        json={
            "category_id": str(cat.id),
            "amount": 800,
            "month": _next_month_str(),
            "is_recurring": True,
        },
        headers=auth_headers,
    )

    # Should not appear for current month
    list_resp = await client.get(
        "/api/budgets",
        params={"month": _current_month_str()},
        headers=auth_headers,
    )
    budgets = list_resp.json()
    cat_budgets = [b for b in budgets if b["category_id"] == str(cat.id)]
    assert len(cat_budgets) == 0


@pytest.mark.asyncio
async def test_budget_comparison_resolves_recurring(client, auth_headers, test_categories, test_transactions):
    """Budget comparison endpoint should resolve recurring budgets correctly."""
    cat = test_categories[0]  # Alimentação — has spending in test_transactions

    # Create recurring budget
    await client.post(
        "/api/budgets",
        json={
            "category_id": str(cat.id),
            "amount": 200,
            "month": _current_month_str(),
            "is_recurring": True,
        },
        headers=auth_headers,
    )

    # Check comparison
    comp_resp = await client.get(
        "/api/budgets/comparison",
        params={"month": _current_month_str()},
        headers=auth_headers,
    )
    assert comp_resp.status_code == 200
    comparisons = comp_resp.json()
    cat_comp = [c for c in comparisons if c["category_id"] == str(cat.id)]
    assert len(cat_comp) == 1
    assert float(cat_comp[0]["budget_amount"]) == 200.0
    assert cat_comp[0]["is_recurring"] is True


@pytest.mark.asyncio
async def test_update_recurring_creates_new_record(client, auth_headers, test_categories):
    """Editing a recurring budget from a later month creates a new record; old one stays."""
    cat = test_categories[0]

    # Create recurring budget for current month
    create_resp = await client.post(
        "/api/budgets",
        json={
            "category_id": str(cat.id),
            "amount": 400,
            "month": _current_month_str(),
            "is_recurring": True,
        },
        headers=auth_headers,
    )
    original_id = create_resp.json()["id"]

    next_month = _next_month_str()

    # Update with a new effective month
    update_resp = await client.patch(
        f"/api/budgets/{original_id}",
        json={"amount": 600, "effective_month": next_month},
        headers=auth_headers,
    )
    assert update_resp.status_code == 200
    new_data = update_resp.json()
    assert new_data["id"] != original_id  # New record created
    assert float(new_data["amount"]) == 600.0
    assert new_data["is_recurring"] is True

    # Current month should still show original amount
    list_resp = await client.get(
        "/api/budgets",
        params={"month": _current_month_str()},
        headers=auth_headers,
    )
    cat_budgets = [b for b in list_resp.json() if b["category_id"] == str(cat.id)]
    assert len(cat_budgets) == 1
    assert float(cat_budgets[0]["amount"]) == 400.0

    # Next month should show new amount
    list_resp2 = await client.get(
        "/api/budgets",
        params={"month": next_month},
        headers=auth_headers,
    )
    cat_budgets2 = [b for b in list_resp2.json() if b["category_id"] == str(cat.id)]
    assert len(cat_budgets2) == 1
    assert float(cat_budgets2[0]["amount"]) == 600.0


@pytest.mark.asyncio
async def test_delete_recurring_previous_takes_effect(client, auth_headers, test_categories):
    """Deleting a newer recurring budget makes an older one take effect again."""
    cat = test_categories[1]

    # Create recurring budget for current month
    await client.post(
        "/api/budgets",
        json={
            "category_id": str(cat.id),
            "amount": 100,
            "month": _current_month_str(),
            "is_recurring": True,
        },
        headers=auth_headers,
    )

    next_month = _next_month_str()

    # Create newer recurring for next month
    create_resp = await client.post(
        "/api/budgets",
        json={
            "category_id": str(cat.id),
            "amount": 200,
            "month": next_month,
            "is_recurring": True,
        },
        headers=auth_headers,
    )
    newer_id = create_resp.json()["id"]

    # Next month should show 200
    list_resp = await client.get(
        "/api/budgets",
        params={"month": next_month},
        headers=auth_headers,
    )
    cat_budgets = [b for b in list_resp.json() if b["category_id"] == str(cat.id)]
    assert float(cat_budgets[0]["amount"]) == 200.0

    # Delete the newer one
    del_resp = await client.delete(f"/api/budgets/{newer_id}", headers=auth_headers)
    assert del_resp.status_code == 204

    # Next month should now fall back to 100
    list_resp2 = await client.get(
        "/api/budgets",
        params={"month": next_month},
        headers=auth_headers,
    )
    cat_budgets2 = [b for b in list_resp2.json() if b["category_id"] == str(cat.id)]
    assert len(cat_budgets2) == 1
    assert float(cat_budgets2[0]["amount"]) == 100.0


# A limit that is not positive, or that does not fit Numeric(15, 2), used to
# reach the database: the first ones were stored as they came, the large ones
# came back as a 400 carrying the driver's exception text. The last entry is
# the one that only overflows once the column rounds it.
OUT_OF_RANGE_AMOUNTS = ["-5", "-0.01", 0, "1e20", 99999999999999, "9999999999999.999"]
# An edit accepts 0: the budgets screen clears a limit by PATCHing it, and the
# zero row is the tombstone that stops a recurring series.
OUT_OF_RANGE_UPDATE_AMOUNTS = ["-5", "-0.01", "1e20", 99999999999999, "9999999999999.999"]


def _assert_readable_error(response, status_code: int) -> None:
    assert response.status_code == status_code
    body = response.text.lower()
    assert "asyncpg" not in body
    assert "sqlalchemy" not in body
    assert "numericvalueoutofrange" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", OUT_OF_RANGE_AMOUNTS)
async def test_create_budget_rejects_an_out_of_range_limit(
    client, auth_headers, test_categories, amount
):
    response = await client.post(
        "/api/budgets",
        json={
            "category_id": str(test_categories[0].id),
            "amount": amount,
            "month": _current_month_str(),
        },
        headers=auth_headers,
    )
    _assert_readable_error(response, 422)
    assert response.json()["detail"][0]["loc"] == ["body", "amount"]


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", OUT_OF_RANGE_UPDATE_AMOUNTS)
async def test_update_budget_rejects_an_out_of_range_limit(
    client, auth_headers, test_categories, amount
):
    created = await client.post(
        "/api/budgets",
        json={
            "category_id": str(test_categories[0].id),
            "amount": 500,
            "month": _current_month_str(),
        },
        headers=auth_headers,
    )
    assert created.status_code == 201
    budget_id = created.json()["id"]

    response = await client.patch(
        f"/api/budgets/{budget_id}", json={"amount": amount}, headers=auth_headers
    )
    _assert_readable_error(response, 422)

    listed = await client.get(
        "/api/budgets", params={"month": _current_month_str()}, headers=auth_headers
    )
    stored = [b for b in listed.json() if b["id"] == budget_id]
    assert float(stored[0]["amount"]) == 500.0


@pytest.mark.asyncio
async def test_update_budget_accepts_zero_to_clear_it(client, auth_headers, test_categories):
    """Clearing a limit sends amount 0, and the update has to take it.

    The budgets screen does not delete the row: it writes a zero limit, which
    masks the budget from that month on (planBudgetChange). A 0.01 floor here
    turned that PATCH into a 422 and left the budget uncleareable (issue #406).
    """
    created = await client.post(
        "/api/budgets",
        json={
            "category_id": str(test_categories[0].id),
            "amount": 500,
            "month": _current_month_str(),
        },
        headers=auth_headers,
    )
    assert created.status_code == 201
    budget_id = created.json()["id"]

    response = await client.patch(
        f"/api/budgets/{budget_id}", json={"amount": 0}, headers=auth_headers
    )
    assert response.status_code == 200
    assert float(response.json()["amount"]) == 0.0

    listed = await client.get(
        "/api/budgets", params={"month": _current_month_str()}, headers=auth_headers
    )
    stored = [b for b in listed.json() if b["id"] == budget_id]
    assert float(stored[0]["amount"]) == 0.0


@pytest.mark.asyncio
async def test_clearing_a_recurring_budget_writes_the_tombstone_for_later_months(
    client, auth_headers, test_categories
):
    """The recurring series is stopped by a zero row from the chosen month on."""
    cat = test_categories[0]
    created = await client.post(
        "/api/budgets",
        json={
            "category_id": str(cat.id),
            "amount": 300,
            "month": _current_month_str(),
            "is_recurring": True,
        },
        headers=auth_headers,
    )
    assert created.status_code == 201

    response = await client.patch(
        f"/api/budgets/{created.json()['id']}",
        json={"amount": 0, "effective_month": _next_month_str()},
        headers=auth_headers,
    )
    assert response.status_code == 200

    listed = await client.get(
        "/api/budgets", params={"month": _next_month_str()}, headers=auth_headers
    )
    cat_budgets = [b for b in listed.json() if b["category_id"] == str(cat.id)]
    assert len(cat_budgets) == 1
    assert float(cat_budgets[0]["amount"]) == 0.0
    assert cat_budgets[0]["is_recurring"] is True


def test_budget_limit_bounds_are_the_column_scale():
    """9,999,999,999,999.99 is the last limit Numeric(15, 2) holds."""
    ceiling = Decimal("9999999999999.99")
    assert validate_budget_amount(ceiling) == ceiling

    for too_large in ("9999999999999.991", "9999999999999.999", "10000000000000", "1E+20"):
        with pytest.raises(PydanticCustomError):
            validate_budget_amount(Decimal(too_large))

    # An edit may write the clearing zero; a create may not start at nothing.
    assert validate_budget_amount(Decimal("0"), allow_zero=True) == 0
    with pytest.raises(PydanticCustomError):
        validate_budget_amount(Decimal("0"))
    with pytest.raises(PydanticCustomError):
        validate_budget_amount(Decimal("-0.01"), allow_zero=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", OUT_OF_RANGE_AMOUNTS)
async def test_batch_rejects_an_out_of_range_limit(
    client, auth_headers, test_categories, amount
):
    response = await client.post(
        "/api/budgets/batch",
        json={
            "month": _current_month_str(),
            "items": [{"category_id": str(test_categories[0].id), "amount": amount}],
        },
        headers=auth_headers,
    )
    _assert_readable_error(response, 422)


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", ["0.01", "9999999.99", 12.34])
async def test_budget_accepts_the_smallest_and_a_large_valid_limit(
    client, auth_headers, test_categories, amount
):
    response = await client.post(
        "/api/budgets",
        json={
            "category_id": str(test_categories[0].id),
            "amount": amount,
            "month": _current_month_str(),
        },
        headers=auth_headers,
    )
    assert response.status_code == 201
    assert float(response.json()["amount"]) == float(amount)


@pytest.mark.asyncio
async def test_budget_amount_error_names_the_bound(
    client, auth_headers, test_categories
):
    """The message travels in the 422 so the screen can translate it."""

    async def post(amount):
        return await client.post(
            "/api/budgets",
            json={
                "category_id": str(test_categories[0].id),
                "amount": amount,
                "month": _current_month_str(),
            },
            headers=auth_headers,
        )

    too_small = await post(0)
    assert {
        "type": too_small.json()["detail"][0]["type"],
        "msg": too_small.json()["detail"][0]["msg"],
    } == {
        "type": "budget_amount_not_positive",
        "msg": "The budget limit must be at least 0.01",
    }

    too_large = await post("1e20")
    assert {
        "type": too_large.json()["detail"][0]["type"],
        "msg": too_large.json()["detail"][0]["msg"],
    } == {
        "type": "budget_amount_too_large",
        "msg": "The budget limit is too large",
    }


@pytest.mark.asyncio
async def test_create_budget_rejects_a_category_of_another_workspace(
    client, auth_headers, session, test_user,
):
    """A real category of another workspace is refused like an unknown one.

    The category exists and is the user's own, so only the workspace scope can
    refuse it; an invented id would prove nothing about the check.
    """
    other = Workspace(
        id=uuid.uuid4(),
        name="Other household",
        kind="personal",
        created_by_user_id=test_user.id,
    )
    session.add(other)
    await session.flush()
    session.add(
        WorkspaceMember(
            id=uuid.uuid4(), workspace_id=other.id, user_id=test_user.id, role="owner"
        )
    )
    foreign = Category(user_id=test_user.id, workspace_id=other.id, name="Foreign groceries")
    session.add(foreign)
    await session.commit()

    response = await client.post(
        "/api/budgets",
        json={
            "category_id": str(foreign.id),
            "amount": 100,
            "month": _current_month_str(),
        },
        headers=auth_headers,
    )
    _assert_readable_error(response, 400)
    assert response.json()["detail"] == "Category not found"


@pytest.mark.asyncio
async def test_create_budget_twice_answers_a_readable_error(
    client, auth_headers, test_categories
):
    payload = {
        "category_id": str(test_categories[0].id),
        "amount": 100,
        "month": _current_month_str(),
    }
    assert (
        await client.post("/api/budgets", json=payload, headers=auth_headers)
    ).status_code == 201

    response = await client.post("/api/budgets", json=payload, headers=auth_headers)
    _assert_readable_error(response, 400)
    assert response.json()["detail"] == (
        "A budget for this category already exists for this month"
    )


@pytest.mark.asyncio
async def test_budget_rollover_flags_and_comparison_and_forecast_endpoints(
    client, auth_headers, test_categories
):
    """API exposes rollover/reset_rollover on create/batch/patch and returns
    carryover/effective budget fields on comparison, rollover-summary, and forecast."""
    cat = test_categories[0]
    m1 = _month_str(1)
    m2 = _month_str(2)
    m3 = _month_str(3)

    create_resp = await client.post(
        "/api/budgets",
        json={
            "category_id": str(cat.id),
            "amount": 500,
            "month": m1,
            "is_recurring": True,
            "rollover": True,
        },
        headers=auth_headers,
    )
    assert create_resp.status_code == 201
    created = create_resp.json()
    assert created["rollover"] is True
    assert created["reset_rollover"] is False

    # Split at m2 with reset_rollover=True
    patch_resp = await client.patch(
        f"/api/budgets/{created['id']}",
        json={"amount": 600, "effective_month": m2, "reset_rollover": True},
        headers=auth_headers,
    )
    assert patch_resp.status_code == 200
    patched = patch_resp.json()
    assert patched["id"] != created["id"]
    assert patched["rollover"] is True
    assert patched["reset_rollover"] is True

    # Batch create with rollover=True on another category
    cat2 = test_categories[1]
    batch_resp = await client.post(
        "/api/budgets/batch",
        json={
            "month": m1,
            "is_recurring": False,
            "rollover": True,
            "items": [{"category_id": str(cat2.id), "amount": 250}],
        },
        headers=auth_headers,
    )
    assert batch_resp.status_code == 201
    assert batch_resp.json()[0]["rollover"] is True

    # Comparison at m3 chains m2's 600 (since m2 reset carryover_in=0 and spent 0) -> +600 carryover
    comp_resp = await client.get(
        "/api/budgets/comparison",
        params={"month": m3},
        headers=auth_headers,
    )
    assert comp_resp.status_code == 200
    comp_cat = next(c for c in comp_resp.json() if c["category_id"] == str(cat.id))
    assert float(comp_cat["budget_amount"]) == 600.0
    assert comp_cat["rollover"] is True
    assert comp_cat["reset_rollover"] is False
    assert float(comp_cat["carryover_amount"]) == 600.0
    assert float(comp_cat["effective_budget_amount"]) == 1200.0

    # Rollover summary & forecast at m1 over 3 months
    summary_resp = await client.get(
        "/api/budgets/rollover-summary",
        params={"month": m1},
        headers=auth_headers,
    )
    assert summary_resp.status_code == 200
    summary = summary_resp.json()
    assert float(summary["total_budgeted"]) == 750.0
    assert float(summary["total_carryover"]) == 0.0
    assert float(summary["total_effective_budget"]) == 750.0
    sum_cat = next(c for c in summary["categories"] if c["category_id"] == str(cat.id))
    assert sum_cat["rollover_enabled"] is True

    forecast_resp = await client.get(
        "/api/budgets/forecast",
        params={"start_month": m1, "months": 3},
        headers=auth_headers,
    )
    assert forecast_resp.status_code == 200
    items = forecast_resp.json()["items"]
    assert len(items) == 3
    assert float(items[0]["projected_budget"]) == 750.0
    assert float(items[0]["carryover_balance"]) == 0.0
    # m2 resets carryover on cat (0), while cat2's one-off 250 rollover carries forward
    assert float(items[1]["projected_budget"]) == 600.0
    assert float(items[1]["carryover_balance"]) == 250.0
    assert float(items[1]["effective_budget"]) == 850.0
    # m3 inherits cat's 600 (+600 carry from m2) plus cat2's unspent 250 carryover
    assert float(items[2]["projected_budget"]) == 600.0
    assert float(items[2]["carryover_balance"]) == 850.0
    assert float(items[2]["effective_budget"]) == 1450.0


@pytest.mark.asyncio
async def test_zero_and_unassigned_rollover_budget_api_flow(
    client, auth_headers, test_categories
):
    """POST /api/budgets accepts amount=0 only when rollover or reset_rollover
    is enabled, and both explicit $0 and unassigned months preserve carryover
    across comparison, rollover-summary, and forecast."""
    cat_zero = test_categories[0]
    cat_unassigned = test_categories[1]
    m1 = _month_str(1)
    m2 = _month_str(2)
    m3 = _month_str(3)

    # Without rollover or reset_rollover, POST with amount=0 is still rejected.
    rejected = await client.post(
        "/api/budgets",
        json={
            "category_id": str(cat_zero.id),
            "amount": 0,
            "month": m1,
            "rollover": False,
            "reset_rollover": False,
        },
        headers=auth_headers,
    )
    _assert_readable_error(rejected, 422)
    assert rejected.json()["detail"][0]["loc"] == ["body", "amount"]
    assert rejected.json()["detail"][0]["type"] == "budget_amount_not_positive"

    # cat_zero: m1 = 500 recurring rollover, m2 split to 0 with rollover=True
    r1 = await client.post(
        "/api/budgets",
        json={
            "category_id": str(cat_zero.id),
            "amount": 500,
            "month": m1,
            "is_recurring": True,
            "rollover": True,
        },
        headers=auth_headers,
    )
    assert r1.status_code == 201
    r2 = await client.patch(
        f"/api/budgets/{r1.json()['id']}",
        json={"amount": 0, "effective_month": m2, "rollover": True},
        headers=auth_headers,
    )
    assert r2.status_code == 200
    assert float(r2.json()["amount"]) == 0.0
    assert r2.json()["rollover"] is True

    # cat_unassigned: m1 = 300 one-off rollover, nothing assigned in m2/m3
    r3 = await client.post(
        "/api/budgets",
        json={
            "category_id": str(cat_unassigned.id),
            "amount": 300,
            "month": m1,
            "is_recurring": False,
            "rollover": True,
        },
        headers=auth_headers,
    )
    assert r3.status_code == 201

    # Comparison in m2 and m3 returns carried-over available balances for both
    for target_m in (m2, m3):
        comp = await client.get(
            "/api/budgets/comparison", params={"month": target_m}, headers=auth_headers
        )
        assert comp.status_code == 200
        by_cat = {c["category_id"]: c for c in comp.json()}
        assert float(by_cat[str(cat_zero.id)]["budget_amount"]) == 0.0
        assert by_cat[str(cat_zero.id)]["rollover"] is True
        assert float(by_cat[str(cat_zero.id)]["carryover_amount"]) == 500.0
        assert float(by_cat[str(cat_zero.id)]["effective_budget_amount"]) == 500.0

        assert by_cat[str(cat_unassigned.id)]["budget_amount"] is None
        assert by_cat[str(cat_unassigned.id)]["rollover"] is True
        assert float(by_cat[str(cat_unassigned.id)]["carryover_amount"]) == 300.0
        assert float(by_cat[str(cat_unassigned.id)]["effective_budget_amount"]) == 300.0

    # Rollover summary in m2 includes both carried-over categories
    summary = (
        await client.get(
            "/api/budgets/rollover-summary", params={"month": m2}, headers=auth_headers
        )
    ).json()
    assert float(summary["total_budgeted"]) == 0.0
    assert float(summary["total_carryover"]) == 800.0
    assert float(summary["total_effective_budget"]) == 800.0

    # POST with amount=0 and reset_rollover=True clears carryover on the unassigned month
    reset_resp = await client.post(
        "/api/budgets",
        json={
            "category_id": str(cat_unassigned.id),
            "amount": 0,
            "month": m3,
            "is_recurring": False,
            "rollover": True,
            "reset_rollover": True,
        },
        headers=auth_headers,
    )
    assert reset_resp.status_code == 201
    comp_m3 = {
        c["category_id"]: c
        for c in (
            await client.get(
                "/api/budgets/comparison", params={"month": m3}, headers=auth_headers
            )
        ).json()
    }
    assert float(comp_m3[str(cat_unassigned.id)]["carryover_amount"]) == 0.0
    assert float(comp_m3[str(cat_unassigned.id)]["effective_budget_amount"]) == 0.0
