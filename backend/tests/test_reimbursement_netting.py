"""How reimbursement allocations net user-level P&L (#1126, ADR 0033).

The parts returned by `reimbursement_offset_parts` come off the full-row
totals: positive takes off its direction, negative adds to it.
"""

import uuid
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.app_clock import app_today
from app.models.category import Category
from app.models.transaction import Transaction
from app.models.transaction_category_line import TransactionCategoryLine
from app.schemas.reimbursement import ReimbursementAllocationInput
from app.services import reimbursement_service
from app.services._query_filters import forecast_owner_share_fractions
from app.services.reimbursement_netting import (
    reimbursement_offset_parts,
    reimbursement_share_fractions,
    tag_reimbursed_parts,
)

TODAY = app_today()
MONTH = TODAY.replace(day=1)
PREV = (MONTH - timedelta(days=1)).replace(day=1)


@pytest.fixture
def category(session, test_user, test_workspace):
    async def make(name="Food", **flags) -> Category:
        cat = Category(
            user_id=test_user.id, workspace_id=test_workspace.id,
            name=name, icon="x", color="#000000", **flags,
        )
        session.add(cat)
        await session.flush()
        return cat

    return make


@pytest.fixture
def make_tx(session, test_user, test_account, test_workspace):
    async def make(amount, type_="debit", **extra) -> Transaction:
        tx = Transaction(
            id=uuid.uuid4(),
            user_id=extra.pop("user_id", test_user.id),
            workspace_id=test_workspace.id,
            account_id=test_account.id,
            description="Row",
            amount=Decimal(str(amount)),
            currency=extra.pop("currency", test_account.currency),
            date=extra.pop("date", MONTH),
            type=type_,
            source="manual",
            **extra,
        )
        session.add(tx)
        await session.flush()
        return tx

    return make


async def _link(session, anchor, *pairs):
    await reimbursement_service.replace_allocations(
        session,
        anchor,
        [
            ReimbursementAllocationInput(counterpart_id=tx.id, amount=Decimal(str(amount)))
            for tx, amount in pairs
        ],
    )


async def _parts(session, test_user, start=MONTH, end=None, **kwargs):
    parts = await reimbursement_offset_parts(
        session, test_user.id, start, end or TODAY, end_inclusive=True, **kwargs
    )
    totals: dict = defaultdict(Decimal)
    for part in parts:
        totals[(part.category_id, part.type)] += part.amount
    return {key: value.quantize(Decimal("0.01")) for key, value in totals.items() if value}


@pytest.mark.asyncio
async def test_a_partly_paid_back_dinner_counts_only_the_users_share(
    session, test_user, make_tx, category
):
    food, transfers_in = await category("Food"), await category("Paybacks")
    dinner = await make_tx(100, category_id=food.id)
    alice = await make_tx(33, "credit", category_id=transfers_in.id)
    bob = await make_tx(33, "credit", category_id=transfers_in.id)
    await _link(session, dinner, (alice, 33), (bob, 33))

    assert await _parts(session, test_user) == {
        (food.id, "debit"): Decimal("66.00"),
        (transfers_in.id, "credit"): Decimal("66.00"),
    }


@pytest.mark.asyncio
async def test_an_income_anchor_nets_the_expenses_paid_out_of_it(
    session, test_user, make_tx, category
):
    pool, dining = await category("Pool"), await category("Dining")
    collected = await make_tx(200, "credit", category_id=pool.id)
    spends = [await make_tx(50, category_id=dining.id) for _ in range(3)]
    await _link(session, collected, *[(tx, 50) for tx in spends])

    assert await _parts(session, test_user) == {
        (pool.id, "credit"): Decimal("150.00"),
        (dining.id, "debit"): Decimal("150.00"),
    }


@pytest.mark.asyncio
async def test_paid_back_more_than_in_full_counts_the_excess_the_other_way(
    session, test_user, make_tx, category
):
    gifts = await category("Gifts")
    gift = await make_tx(100, category_id=gifts.id)
    payback = await make_tx(150, "credit")
    await _link(session, gift, (payback, 150))

    # The gift's 100 of spending goes, and 50 of income appears in Gifts.
    assert await _parts(session, test_user) == {
        (gifts.id, "debit"): Decimal("100.00"),
        (gifts.id, "credit"): Decimal("-50.00"),
        (None, "credit"): Decimal("150.00"),
    }


@pytest.mark.asyncio
async def test_each_side_lands_in_its_own_period(session, test_user, make_tx, category):
    food = await category("Food")
    dinner = await make_tx(100, category_id=food.id, date=PREV)
    payback = await make_tx(60, "credit", date=MONTH)
    await _link(session, dinner, (payback, 60))

    assert await _parts(session, test_user, start=PREV, end=MONTH - timedelta(days=1)) == {
        (food.id, "debit"): Decimal("60.00"),
    }
    assert await _parts(session, test_user) == {(None, "credit"): Decimal("60.00")}


@pytest.mark.asyncio
async def test_a_counterpart_split_across_two_anchors(session, test_user, make_tx, category):
    food, drinks = await category("Food"), await category("Drinks")
    first = await make_tx(30, category_id=food.id)
    second = await make_tx(40, category_id=drinks.id)
    payback = await make_tx(60, "credit")
    await _link(session, first, (payback, 30))
    await _link(session, second, (payback, 25))

    assert await _parts(session, test_user) == {
        (food.id, "debit"): Decimal("30.00"),
        (drinks.id, "debit"): Decimal("25.00"),
        (None, "credit"): Decimal("55.00"),
    }


@pytest.mark.asyncio
async def test_an_anchor_with_category_lines_nets_them_in_proportion(
    session, test_user, test_workspace, make_tx, category
):
    food, home = await category("Food"), await category("Home")
    receipt = await make_tx(100, has_category_lines=True)
    for position, (cat, amount) in enumerate(((food, 75), (home, 25))):
        session.add(
            TransactionCategoryLine(
                workspace_id=test_workspace.id, transaction_id=receipt.id,
                category_id=cat.id, amount=Decimal(amount), position=position,
            )
        )
    await session.flush()
    await session.refresh(receipt, ["category_lines"])
    refund = await make_tx(40, "credit")
    await _link(session, receipt, (refund, 40))

    assert await _parts(session, test_user) == {
        (food.id, "debit"): Decimal("30.00"),
        (home.id, "debit"): Decimal("10.00"),
        (None, "credit"): Decimal("40.00"),
    }


@pytest.mark.asyncio
async def test_converts_at_the_counterparts_stored_rate(session, test_user, make_tx, category):
    food = await category("Food")
    dinner = await make_tx(100, currency="EUR", amount_primary=Decimal("1100"), category_id=food.id)
    payback = await make_tx(550, "credit", currency="SEK", amount_primary=Decimal("550"))
    await _link(session, dinner, (payback, 275))

    assert await _parts(session, test_user, primary_currency="SEK") == {
        (food.id, "debit"): Decimal("275.00"),
        (None, "credit"): Decimal("275.00"),
    }


@pytest.mark.asyncio
async def test_a_counterpart_without_any_rate_nets_nothing(
    session, test_user, make_tx, category, monkeypatch
):
    from app.services import fx_rate_service

    async def no_rate(*args, **kwargs):
        return None

    monkeypatch.setattr(fx_rate_service, "_resolve_rate", no_rate)
    food = await category("Food")
    dinner = await make_tx(100, category_id=food.id, amount_primary=Decimal("100"))
    payback = await make_tx(550, "credit", currency="SEK")
    await _link(session, dinner, (payback, 550))

    assert await _parts(session, test_user, primary_currency="BRL") == {}


@pytest.mark.asyncio
async def test_a_counterpart_a_sync_shrank_is_scaled_down(session, test_user, make_tx, category):
    food = await category("Food")
    first = await make_tx(100, category_id=food.id)
    second = await make_tx(100, category_id=food.id)
    payback = await make_tx(60, "credit")
    await _link(session, first, (payback, 30))
    await _link(session, second, (payback, 30))
    payback.amount = Decimal("30")
    await session.flush()

    assert await _parts(session, test_user) == {
        (food.id, "debit"): Decimal("30.00"),
        (None, "credit"): Decimal("30.00"),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"is_ignored": True},
        {"exclude_from_pnl": True},
        {"transfer_pair_id": uuid.uuid4()},
    ],
)
async def test_an_allocation_counts_only_while_both_rows_do(
    session, test_user, make_tx, category, change
):
    food = await category("Food")
    for side in ("anchor", "counterpart"):
        dinner = await make_tx(100, category_id=food.id)
        payback = await make_tx(60, "credit")
        await _link(session, dinner, (payback, 60))
        target = dinner if side == "anchor" else payback
        for field, value in change.items():
            setattr(target, field, value)
        await session.flush()

        assert await _parts(session, test_user) == {}, side
        for field in change:
            setattr(target, field, None if field == "transfer_pair_id" else False)
        await session.flush()
        await _link(session, dinner)


@pytest.mark.asyncio
async def test_an_allocation_stops_counting_when_a_row_gets_an_ignored_category(
    session, test_user, make_tx, category
):
    food, ignored = await category("Food"), await category("Ignored", is_ignored=True)
    dinner = await make_tx(100, category_id=food.id)
    payback = await make_tx(60, "credit")
    await _link(session, dinner, (payback, 60))
    payback.category_id = ignored.id
    await session.flush()

    assert await _parts(session, test_user) == {}


@pytest.mark.asyncio
async def test_pending_and_future_sides_are_left_to_the_forecast(
    session, test_user, make_tx, category
):
    food = await category("Food")
    dinner = await make_tx(100, category_id=food.id)
    pending = await make_tx(30, "credit", status="pending")
    future = await make_tx(20, "credit", date=TODAY + timedelta(days=3))
    await _link(session, dinner, (pending, 30), (future, 20))

    # The posted anchor nets both; the counterparts wait for the forecast.
    assert await _parts(session, test_user) == {(food.id, "debit"): Decimal("50.00")}
    assert await reimbursement_share_fractions(session, [pending, future]) == {
        pending.id: Decimal("0"),
        future.id: Decimal("0"),
    }


@pytest.mark.asyncio
async def test_forecast_fractions_for_an_anchor(session, make_tx, category):
    food = await category("Food")
    dinner = await make_tx(100, category_id=food.id, status="pending")
    partial = await make_tx(25, "credit")
    await _link(session, dinner, (partial, 25))
    gift = await make_tx(100, category_id=food.id, status="pending")
    await _link(session, gift, (await make_tx(150, "credit"), 150))

    assert await reimbursement_share_fractions(session, [dinner, gift]) == {
        dinner.id: Decimal("0.75"),
        gift.id: Decimal("-0.5"),
    }


@pytest.mark.asyncio
async def test_parts_stay_in_their_workspace(session, test_user, make_tx, category):
    from app.services.workspace_service import create_workspace

    other = await create_workspace(session, name="Other", creator=test_user)
    food = await category("Food")
    dinner = await make_tx(100, category_id=food.id)
    await _link(session, dinner, (await make_tx(60, "credit"), 60))

    assert await _parts(session, test_user, workspace_id=other.id) == {}


@pytest.mark.asyncio
async def test_a_partly_ignored_row_gives_up_only_its_counted_share(
    session, test_user, test_workspace, make_tx, category
):
    # A 100 payback with 50 in a category that is ignored since: only 50 of it
    # counts as income, so only 50 can come off, on both sides.
    food, shop, hidden = await category("Food"), await category("Shop"), await category("Hidden")
    dinner = await make_tx(100, category_id=food.id)
    payback = await make_tx(100, "credit", has_category_lines=True)
    for position, (cat, amount) in enumerate(((shop, 50), (hidden, 50))):
        session.add(TransactionCategoryLine(
            workspace_id=test_workspace.id, transaction_id=payback.id,
            category_id=cat.id, amount=Decimal(amount), position=position,
        ))
    await session.flush()
    await session.refresh(payback, ["category_lines"])
    await _link(session, dinner, (payback, 100))
    hidden.is_ignored = True
    await session.flush()

    assert await _parts(session, test_user) == {
        (shop.id, "credit"): Decimal("50.00"),
        (food.id, "debit"): Decimal("50.00"),
    }


@pytest.mark.asyncio
async def test_a_pending_anchor_keeps_the_fx_residual_the_posted_path_keeps(session, make_tx):
    # The same currency on both rows, booked at different primary values: the
    # posted path leaves 10 of the 120 expense, so the P&L forecast must too.
    expense = await make_tx(100, status="pending", amount_primary=Decimal("120"))
    payback = await make_tx(100, "credit", status="pending", amount_primary=Decimal("110"))
    await _link(session, expense, (payback, 100))

    in_primary = await reimbursement_share_fractions(session, [expense, payback], in_primary=True)
    native = await reimbursement_share_fractions(session, [expense, payback])

    assert in_primary[expense.id] == pytest.approx(Decimal("10") / Decimal("120"))
    assert in_primary[payback.id] == Decimal("0")
    # The balance curve works in the account's currency and keeps the native share.
    assert native[expense.id] == Decimal("0")


@pytest.mark.asyncio
async def test_the_pending_forecast_takes_off_only_what_counts(
    session, test_workspace, make_tx, category
):
    # A pending 100 expense paid back by a pending 100 credit that is half in
    # an ignored category: the posted path takes 50 off, so the forecast must
    # leave the expense 50 and the credit's counted income nothing.
    shop, hidden = await category("Shop"), await category("Hidden")
    expense = await make_tx(100, status="pending")
    payback = await make_tx(100, "credit", status="pending", has_category_lines=True)
    for position, (cat, amount) in enumerate(((shop, 50), (hidden, 50))):
        session.add(TransactionCategoryLine(
            workspace_id=test_workspace.id, transaction_id=payback.id,
            category_id=cat.id, amount=Decimal(amount), position=position,
        ))
    await session.flush()
    await _link(session, expense, (payback, 100))
    hidden.is_ignored = True
    await session.flush()
    # The forecast reads rows with their categories loaded.
    await session.refresh(expense, ["category", "category_lines"])
    await session.refresh(payback, ["category", "category_lines"])

    fractions = await reimbursement_share_fractions(
        session, [expense, payback], clamp=True, in_primary=True
    )

    assert fractions[expense.id] == Decimal("0.5")
    assert fractions[payback.id] == Decimal("0")


async def _member_displaying(session, test_workspace, currency: str):
    """A member of the fixture user's (BRL) workspace who displays `currency`,
    so the rows they save are stamped in it (#269)."""
    from app.models.user import User
    from app.models.workspace import WorkspaceMember

    member = User(
        id=uuid.uuid4(),
        email=f"{currency.lower()}-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="x",
        preferences={"currency_display": currency},
    )
    session.add(member)
    await session.flush()
    session.add(WorkspaceMember(
        id=uuid.uuid4(), workspace_id=test_workspace.id, user_id=member.id, role="editor",
    ))
    await session.flush()
    return member


@pytest.fixture
async def dollar_member(session, test_workspace):
    """A member who displays USD, so the rows he saves are stamped in dollars."""
    return await _member_displaying(session, test_workspace, "USD")


@pytest.mark.asyncio
async def test_a_members_link_nets_in_the_viewers_currency(
    session, test_user, test_workspace, make_tx, category, dollar_member
):
    # The USD member's BRL 200 purchase (stamped USD 40) paid back by a BRL 80
    # refund (stamped USD 16). The BRL viewer's totals read both rows as their
    # own BRL amount, so 80 comes off, not the 16 of the dollar stamp.
    food = await category("Food")
    dinner = await make_tx(
        200, currency="BRL", amount_primary=Decimal("40"), category_id=food.id,
        user_id=dollar_member.id,
    )
    refund = await make_tx(
        80, "credit", currency="BRL", amount_primary=Decimal("16"), user_id=dollar_member.id,
    )
    await _link(session, dinner, (refund, 80))

    assert await _parts(
        session, test_user, primary_currency="BRL", workspace_id=test_workspace.id
    ) == {
        (food.id, "debit"): Decimal("80.00"),
        (None, "credit"): Decimal("80.00"),
    }

    # The expense list takes the same 80 off the purchase. Its primary part
    # stays in the owner's currency, like the row's stamp the list converts.
    assert await _listed_part(session, test_user, test_workspace, dinner, refund) == (
        Decimal("80.00"), Decimal("16.00"),
    )


@pytest.mark.asyncio
async def test_a_refund_a_member_saved_nets_the_viewers_purchase_in_her_currency(
    session, test_user, test_workspace, make_tx, category, dollar_member
):
    # The viewer's BRL 200 purchase, paid back by the USD member's BRL 80
    # refund (stamped USD 16): 80 comes off both, not 16.
    food = await category("Food")
    dinner = await make_tx(
        200, currency="BRL", amount_primary=Decimal("200"), category_id=food.id,
    )
    refund = await make_tx(
        80, "credit", currency="BRL", amount_primary=Decimal("16"), user_id=dollar_member.id,
    )
    await _link(session, dinner, (refund, 80))

    assert await _parts(
        session, test_user, primary_currency="BRL", workspace_id=test_workspace.id
    ) == {
        (food.id, "debit"): Decimal("80.00"),
        (None, "credit"): Decimal("80.00"),
    }
    assert await _listed_part(session, test_user, test_workspace, dinner, refund) == (
        Decimal("80.00"), Decimal("80.00"),
    )


async def _listed_part(session, test_user, test_workspace, anchor, counterpart):
    """What the BRL viewer's expense list takes off `anchor`."""
    for tx in (anchor, counterpart):
        await session.refresh(tx, ["category", "category_lines"])
    anchor.reimbursement_role, counterpart.reimbursement_role = "anchor", "counterpart"
    await tag_reimbursed_parts(
        session, [anchor, counterpart], test_user.id, test_workspace.id, "expense",
        primary_currency="BRL",
    )
    return anchor.reimbursed_part, anchor.reimbursed_part_primary


@pytest.mark.asyncio
async def test_a_pending_purchase_paid_back_by_a_members_refund_nets_in_the_viewers_currency(
    session, make_tx, category, dollar_member
):
    # The viewer's own pending BRL 200 purchase, paid back by the USD member's
    # BRL 80 refund (stamped USD 16): the projection keeps 120, not 184.
    food = await category("Food")
    dinner = await make_tx(
        200, currency="BRL", amount_primary=Decimal("200"), category_id=food.id,
        status="pending",
    )
    refund = await make_tx(
        80, "credit", currency="BRL", amount_primary=Decimal("16"), user_id=dollar_member.id,
    )
    await _link(session, dinner, (refund, 80))

    await session.refresh(dinner, ["category", "category_lines"])

    fractions = await reimbursement_share_fractions(
        session, [dinner], clamp=True, in_primary=True
    )

    assert fractions[dinner.id] * 200 == Decimal("120")


def _usd_rate(quote: str, rate: str, when):
    from app.models.fx_rate import FxRate

    return FxRate(
        id=uuid.uuid4(), base_currency="USD", quote_currency=quote,
        rate=Decimal(rate), date=when, source="test",
    )


@pytest.mark.asyncio
async def test_a_pending_purchase_takes_off_what_a_members_refund_is_worth_when_posted(
    session, make_tx, category, dollar_member
):
    # The viewer's pending USD 100 purchase, stamped BRL 500, paid back in full
    # by the USD member's USD 40 refund (stamped USD 40), worth BRL 160 on its
    # date. The posted path would take 160 off, so the projection keeps 340.
    session.add(_usd_rate("BRL", "4", MONTH))
    food = await category("Food")
    dinner = await make_tx(
        100, currency="USD", amount_primary=Decimal("500"), category_id=food.id,
        status="pending",
    )
    refund = await make_tx(
        40, "credit", currency="USD", amount_primary=Decimal("40"), user_id=dollar_member.id,
    )
    await _link(session, dinner, (refund, 40))
    await session.refresh(dinner, ["category", "category_lines"])

    fractions = await reimbursement_share_fractions(
        session, [dinner], clamp=True, in_primary=True
    )

    assert fractions[dinner.id] * 500 == Decimal("340")


async def _listed(client, auth_headers, test_workspace, direction: str) -> dict:
    """The BRL viewer's income or expense drill-down, by row id."""
    resp = await client.get(
        "/api/transactions",
        headers={**auth_headers, "X-Workspace-Id": str(test_workspace.id)},
        params={
            "type": direction, "user_pnl_only": "true",
            "from": MONTH.isoformat(), "to": TODAY.isoformat(),
        },
    )
    assert resp.status_code == 200, resp.text
    return {item["id"]: item for item in resp.json()["items"]}


@pytest.mark.asyncio
async def test_the_list_keeps_the_viewers_cents_on_a_members_row(
    client, auth_headers, session, test_workspace, make_tx, category, dollar_member
):
    # The USD member's USD 100 purchase reads BRL 500; the viewer's BRL 20.01
    # refund takes 20.01 off it, not the 20.00 of a round trip through USD 4.00.
    session.add(_usd_rate("BRL", "5", MONTH))
    food = await category("Food")
    dinner = await make_tx(
        100, currency="USD", amount_primary=Decimal("100"), category_id=food.id,
        user_id=dollar_member.id,
    )
    refund = await make_tx(20.01, "credit", currency="BRL", amount_primary=Decimal("20.01"))
    await _link(session, dinner, (refund, 20.01))
    await session.commit()

    row = (await _listed(client, auth_headers, test_workspace, "expense"))[str(dinner.id)]

    assert Decimal(str(row["amount_primary"])) == Decimal("500")
    assert Decimal(str(row["reimbursed_part_primary"])) == Decimal("20.01")


@pytest.mark.asyncio
async def test_the_list_keeps_a_one_cent_excess_on_a_members_row(
    client, auth_headers, session, test_workspace, make_tx, category, dollar_member
):
    # The USD member's USD 10 purchase reads BRL 50; the viewer's BRL 50.01
    # refund pays it back a cent beyond itself, and that cent is listed.
    session.add(_usd_rate("BRL", "5", MONTH))
    food = await category("Food")
    dinner = await make_tx(
        10, currency="USD", amount_primary=Decimal("10"), category_id=food.id,
        user_id=dollar_member.id,
    )
    refund = await make_tx(50.01, "credit", currency="BRL", amount_primary=Decimal("50.01"))
    await _link(session, dinner, (refund, 50.01))
    await session.commit()

    row = (await _listed(client, auth_headers, test_workspace, "income"))[str(dinner.id)]

    assert row["reimbursement_excess"] is True
    assert Decimal(str(row["matched_amount_primary"])) == Decimal("0.01")


@pytest.mark.asyncio
@pytest.mark.parametrize("purchase_rate, read_as", [("1", "100"), ("0.8", "125")])
@pytest.mark.parametrize("refund_by", ["dollar_member", "test_user"])
async def test_a_members_pending_purchase_forecasts_what_posting_leaves_the_viewer(
    session, test_user, test_workspace, make_tx, category, dollar_member,
    purchase_rate, read_as, refund_by,
):
    # A USD viewer. A EUR member's pending EUR 100 purchase, stamped EUR 100 on
    # a day USD/EUR was 1, reads USD 100; the USD member's USD 40 refund, saved
    # when USD/EUR was 0.8, takes USD 40 off it once posted. The forecast keeps
    # USD 60, not the 68 of reading the refund in the owner's euros (EUR 32).
    # At 0.8 on both days the purchase reads USD 125 and keeps 85. Saved by the
    # BRL fixture user, the refund is stamped BRL 160 and still reads USD 40.
    euro_member = await _member_displaying(session, test_workspace, "EUR")
    session.add(_usd_rate("EUR", purchase_rate, PREV))
    session.add(_usd_rate("EUR", "0.8", MONTH))
    session.add(_usd_rate("BRL", "4", MONTH))
    food = await category("Food")
    dinner = await make_tx(
        100, currency="EUR", amount_primary=Decimal("100"), category_id=food.id,
        status="pending", date=PREV, user_id=euro_member.id,
    )
    refund_owner, stamp = (
        (dollar_member, "40") if refund_by == "dollar_member" else (test_user, "160")
    )
    refund = await make_tx(
        40, "credit", currency="USD", amount_primary=Decimal(stamp), user_id=refund_owner.id,
    )
    await _link(session, dinner, (refund, 40))
    await session.refresh(dinner, ["category", "category_lines"])

    fractions = await forecast_owner_share_fractions(
        session, test_user.id, [dinner], primary_currency="USD"
    )

    assert fractions[dinner.id] * Decimal(read_as) == Decimal(read_as) - 40


@pytest.mark.asyncio
async def test_the_list_keeps_the_cards_cents_on_a_members_excess(
    client, auth_headers, session, test_workspace, make_tx, category, dollar_member
):
    # The USD member's USD 1.01 purchase reads BRL 4.55 at 4.5; the viewer's
    # BRL 13.65 refund pays it back BRL 9.10 beyond itself, as the card counts
    # it, not the 9.09 of that excess's USD 2.02 converted at 4.5.
    session.add(_usd_rate("BRL", "4.5", MONTH))
    food = await category("Food")
    dinner = await make_tx(
        1.01, currency="USD", amount_primary=Decimal("1.01"), category_id=food.id,
        user_id=dollar_member.id,
    )
    refund = await make_tx(13.65, "credit", currency="BRL", amount_primary=Decimal("13.65"))
    await _link(session, dinner, (refund, 13.65))
    await session.commit()

    row = (await _listed(client, auth_headers, test_workspace, "income"))[str(dinner.id)]

    assert row["reimbursement_excess"] is True
    assert Decimal(str(row["matched_amount_primary"])) == Decimal("9.10")



@pytest.mark.asyncio
async def test_the_dashboard_forecasts_a_members_pending_purchase_in_each_currency(
    session, test_user, test_workspace, make_tx, category
):
    # A USD viewer. A EUR member's pending EUR 100 purchase, stamped EUR 100 on
    # a day USD/EUR was 1, reads USD 100; their posted EUR 40 refund, stamped
    # when USD/EUR was 0.8, reads USD 50. The primary forecast keeps USD 50,
    # and the native one, on the row's own EUR 100, keeps EUR 60, not the 50
    # of the viewer's fraction.
    from app.services import dashboard_service

    test_user.preferences = {"currency_display": "USD"}
    euro_member = await _member_displaying(session, test_workspace, "EUR")
    session.add(_usd_rate("EUR", "0.8", PREV))
    session.add(_usd_rate("EUR", "1", MONTH))
    food = await category("Food")
    dinner = await make_tx(
        100, currency="EUR", amount_primary=Decimal("100"), category_id=food.id,
        status="pending", user_id=euro_member.id,
    )
    refund = await make_tx(
        40, "credit", currency="EUR", amount_primary=Decimal("40"), date=PREV,
        user_id=euro_member.id,
    )
    await _link(session, dinner, (refund, 40))
    await session.commit()

    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)

    assert summary.projected_expenses_primary - summary.monthly_expenses_primary == pytest.approx(50)
    assert summary.projected_expenses - summary.monthly_expenses == pytest.approx(60)
