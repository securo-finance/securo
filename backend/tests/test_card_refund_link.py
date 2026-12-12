"""A card refund the bank names goes back to the purchase it returns.

Same amount, currency and merchant on the same card: linked as a reimbursement. Its category is
never changed.
"""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.category import Category
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.services.card_refund_service import link_card_refunds
from tests.test_card_credit_kind import _day, card  # noqa: F401  (fixture)


def _entry(
    ext_id: str, description: str, amount: float, days_ago: int, operation: str, **extra,
) -> dict:
    return {
        "id": ext_id,
        "description": description,
        "amount": amount,
        "type": "DEBIT" if amount > 0 else "CREDIT",
        "date": f"{_day(days_ago).isoformat()}T12:00:00.000Z",
        "status": "POSTED",
        "currencyCode": "BRL",
        "operationType": operation,
        **extra,
    }


def _buy(ext_id, description, amount, days_ago, **extra):
    return _entry(ext_id, description, amount, days_ago, "PAGAMENTO", **extra)


def _refund(ext_id, description, amount, days_ago, **extra):
    return _entry(ext_id, description, -amount, days_ago, "ESTORNO", **extra)


def _ending(number: str) -> dict:
    return {"creditCardMetadata": {"cardNumber": number}}


async def _category(card, name: str) -> uuid.UUID:  # noqa: F811
    category = Category(id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id, name=name)
    card.session.add(category)
    await card.session.commit()
    return category.id


async def _anchor_of(card, ext_id: str):  # noqa: F811
    refund = await card.row(ext_id)
    return await card.session.scalar(
        select(ReimbursementAllocation.anchor_id).where(ReimbursementAllocation.counterpart_id == refund.id)
    )


@pytest.mark.asyncio
async def test_a_full_refund_is_linked_to_the_purchase_and_keeps_no_category(card):  # noqa: F811
    shopping = await _category(card, "Shopping")
    await card.sync(_buy("buy", "STORE*ONE", 50, 10), _buy("other", "CAFE", 12, 9))
    (await card.row("buy")).category_id = shopping
    await card.session.commit()

    await card.sync(
        _buy("buy", "STORE*ONE", 50, 10), _buy("other", "CAFE", 12, 9),
        _refund("back", "STORE*ONE", 50, 3),
    )

    assert await _anchor_of(card, "back") == (await card.row("buy")).id
    assert (await card.row("back")).category_id is None


@pytest.mark.asyncio
async def test_a_partial_refund_is_left_alone(card):  # noqa: F811
    shopping = await _category(card, "Shopping")
    await card.sync(_buy("buy", "STORE*ONE 1/3", 90, 10))
    (await card.row("buy")).category_id = shopping
    await card.session.commit()

    await card.sync(_buy("buy", "STORE*ONE 1/3", 90, 10), _refund("back", "STORE*ONE", 9.5, 3))

    assert await _anchor_of(card, "back") is None
    assert (await card.row("back")).category_id is None


@pytest.mark.asyncio
async def test_a_same_amount_purchase_elsewhere_does_not_stop_the_link(card):  # noqa: F811
    await card.sync(
        _buy("cafe", "CAFE", 30, 10), _buy("shop", "STORE*ONE", 30, 8),
        _refund("back", "STORE*ONE", 30, 3),
    )

    assert await _anchor_of(card, "back") == (await card.row("shop")).id


@pytest.mark.asyncio
async def test_two_purchases_the_merchant_cannot_tell_apart_are_left_alone(card):  # noqa: F811
    await card.sync(
        _buy("first", "STORE*ONE", 30, 10), _buy("second", "STORE*ONE", 30, 8),
        _refund("back", "STORE*ONE", 30, 3),
    )

    assert await _anchor_of(card, "back") is None


@pytest.mark.asyncio
async def test_a_refund_never_reaches_a_later_purchase(card):  # noqa: F811
    await card.sync(_refund("back", "STORE*ONE", 30, 5), _buy("later", "STORE*ONE", 30, 2))

    assert await _anchor_of(card, "back") is None


@pytest.mark.asyncio
async def test_a_bill_payment_is_not_treated_as_a_refund(card):  # noqa: F811
    await card.sync(
        _buy("buy", "STORE*ONE", 30, 10),
        _entry("paid", "PAYMENT", -30, 3, "PAGAMENTO_FATURA"),
    )

    assert await _anchor_of(card, "paid") is None


@pytest.mark.asyncio
async def test_a_refund_already_linked_by_hand_is_left_alone(card):  # noqa: F811
    await card.sync(_buy("buy", "STORE*ONE", 50, 10), _buy("again", "STORE*ONE", 50, 8))
    await card.sync(
        _buy("buy", "STORE*ONE", 50, 10), _buy("again", "STORE*ONE", 50, 8),
        _refund("back", "STORE*ONE", 50, 3),
    )
    refund = await card.row("back")
    assert await _anchor_of(card, "back") is None

    from app.schemas.reimbursement import ReimbursementAllocationInput
    from app.services import reimbursement_service

    chosen = await card.row("again")
    await reimbursement_service.replace_allocations(
        card.session, chosen, [ReimbursementAllocationInput(counterpart_id=refund.id, amount=Decimal("50"))],
    )
    await card.session.commit()

    assert await link_card_refunds(card.session, card.workspace_id, [refund.id]) == 0
    assert await _anchor_of(card, "back") == chosen.id


@pytest.mark.asyncio
async def test_the_link_nets_the_refund_against_the_purchase(card):  # noqa: F811
    await card.sync(_buy("buy", "STORE*ONE", 50, 10), _refund("back", "STORE*ONE", 50, 3))

    allocation = await card.session.scalar(select(ReimbursementAllocation))
    assert allocation is not None
    assert allocation.amount == Decimal("50.00")


@pytest.mark.asyncio
async def test_a_refund_in_another_currency_is_left_alone(card):  # noqa: F811
    await card.sync(
        _buy("buy", "STORE*ONE", 50, 10), _refund("back", "STORE*ONE", 50, 3, currencyCode="USD"),
    )

    assert (await card.row("back")).currency == "USD"
    assert await _anchor_of(card, "back") is None


@pytest.mark.asyncio
async def test_the_only_purchase_of_that_amount_needs_the_same_merchant(card):  # noqa: F811
    await card.sync(_buy("buy", "STREAMING", 50, 120), _refund("back", "STORE*ONE", 50, 3))

    assert await _anchor_of(card, "back") is None


@pytest.mark.asyncio
async def test_a_renamed_purchase_is_matched_by_what_the_bank_wrote(card):  # noqa: F811
    await card.sync(_buy("buy", "STORE*ONE", 50, 10))
    purchase = await card.row("buy")
    purchase.original_description, purchase.description = "STORE*ONE", "New shoes"
    await card.session.commit()

    await card.sync(_buy("buy", "STORE*ONE", 50, 10), _refund("back", "STORE*ONE", 50, 3))

    assert await _anchor_of(card, "back") == (await card.row("buy")).id


@pytest.mark.asyncio
async def test_a_purchase_on_another_card_of_the_account_is_left_alone(card):  # noqa: F811
    await card.sync(
        _buy("buy", "STORE*ONE", 50, 10, **_ending("1111")),
        _refund("back", "STORE*ONE", 50, 3, **_ending("2222")),
    )

    assert await _anchor_of(card, "back") is None


@pytest.mark.asyncio
async def test_the_card_ending_settles_two_purchases_at_one_merchant(card):  # noqa: F811
    await card.sync(
        _buy("other", "STORE*ONE", 50, 12, **_ending("1111")),
        _buy("buy", "STORE*ONE", 50, 10, **_ending("2222")),
        _refund("back", "STORE*ONE", 50, 3, **_ending("2222")),
    )

    assert await _anchor_of(card, "back") == (await card.row("buy")).id


@pytest.mark.asyncio
async def test_an_ending_the_bank_left_out_does_not_stop_the_link(card):  # noqa: F811
    await card.sync(
        _buy("buy", "STORE*ONE", 50, 10), _refund("back", "STORE*ONE", 50, 3, **_ending("2222")),
    )

    assert await _anchor_of(card, "back") == (await card.row("buy")).id
