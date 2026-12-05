"""One card charge as Nubank's statement file and its Open Finance feed write it."""

import uuid
from datetime import date
from decimal import Decimal
from typing import Literal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.transaction import Transaction
from app.models.user import User
from app.schemas.transaction import TransactionImport
from app.services.import_service import import_transactions
from app.services.transaction_match_service import descriptions_match


@pytest.mark.parametrize(
    "feed,statement",
    [
        ("Padaria Exemplo", "Padaria Exemplo - NuPay"),
        ("Loja Exemplo 3/10", "Loja Exemplo - Parcela 3/10"),
        ("Estorno de Padaria Exemplo - NuPay", "Padaria Exemplo - NuPay"),
        ("IOF de compra internacional", 'IOF de "Loja Exterior"'),
        ("IOF de compra internacional", "IOF de \u201cLoja Exterior\u201d"),
        ('IOF de "Loja Exterior"', "IOF de \u201cLoja Exterior\u201d"),
    ],
)
def test_one_charge_in_both_spellings_matches(feed: str, statement: str):
    assert descriptions_match(feed, statement, card=True)
    assert descriptions_match(statement, feed, card=True)


@pytest.mark.parametrize(
    "feed,statement",
    [
        # Another merchant behind the same payment method.
        ("Padaria", "Padaria Exemplo - NuPay"),
        # Another installment of the same purchase.
        ("Loja Exemplo 3/10", "Loja Exemplo - Parcela 4/10"),
        # The payment method alone names no merchant.
        ("NuPay", "Padaria Exemplo - NuPay"),
        # A refund of another charge.
        ("Estorno de Mercado Exemplo", "Padaria Exemplo"),
        # "IOF" alone is not the tax on a purchase.
        ("IOF", 'IOF de "Loja Exterior"'),
        # Another IOF than the one on an international purchase.
        ("IOF de compra internacional", "IOF de cheque especial"),
        ("IOF de saque no exterior", "IOF de cheque especial"),
        # Two quoted IOF name two purchases.
        ('IOF de "Loja Exterior"', 'IOF de "Outra Loja"'),
        # The method, the word or the installment count only where Nubank
        # writes them.
        ("Padaria Exemplo", "Padaria NuPay Exemplo"),
        ("Pix Padaria", "Pix Estorno de Padaria"),
        ("Loja Exemplo unica", "Loja Exemplo - Parcela unica"),
    ],
)
def test_other_charges_do_not_match(feed: str, statement: str):
    assert not descriptions_match(feed, statement, card=True)


@pytest.mark.parametrize(
    "feed,statement",
    [
        ("Pix", "Estorno de Pix"),
        ("Tarifa Exemplo", "Tarifa Exemplo - NuPay"),
        ("Loja Exemplo 3/10", "Loja Exemplo - Parcela 3/10"),
        ("IOF de compra internacional", 'IOF de "Loja Exterior"'),
    ],
)
def test_card_spellings_stay_on_card_accounts(feed: str, statement: str):
    assert not descriptions_match(feed, statement)


def test_accents_are_folded_on_any_account():
    assert descriptions_match("SERVICOS EXEMPLO LTDA", "Serviços Exemplo Ltda")


def _feed_row(test_user, test_workspace, test_account, description: str, kind: str, day: int):
    return Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        external_id=f"provider-{uuid.uuid4().hex[:8]}",
        description=description,
        amount=Decimal("42.17"),
        date=date(2026, 3, day),
        type=kind,
        source="sync",
        status="posted",
    )


def _statement_row(
    description: str, kind: Literal["debit", "credit"], day: int, fitid: str
) -> TransactionImport:
    return TransactionImport(
        description=description,
        amount=Decimal("42.17"),
        date=date(2026, 3, day),
        type=kind,
        external_id=fitid,
    )


@pytest.mark.asyncio
async def test_a_statement_finds_the_feed_rows_of_its_card_charges(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    test_account.type = "credit_card"
    feed = [
        ("Padaria Exemplo", "debit", 5),
        ("Loja Exemplo 1/3", "debit", 6),
        ("IOF de compra internacional", "debit", 7),
        ("Estorno de Padaria Exemplo - NuPay", "credit", 8),
    ]
    for description, kind, day in feed:
        session.add(_feed_row(test_user, test_workspace, test_account, description, kind, day))
    await session.commit()

    statement = [
        _statement_row("Padaria Exemplo - NuPay", "debit", 5, "fit-1"),
        # The file dates an installment a day after the feed.
        _statement_row("Loja Exemplo - Parcela 1/3", "debit", 7, "fit-2"),
        _statement_row('IOF de "Loja Exterior"', "debit", 7, "fit-3"),
        _statement_row("Padaria Exemplo - NuPay", "credit", 8, "fit-4"),
        # A charge the feed does not list lands.
        _statement_row("Mercado Exemplo - NuPay", "debit", 9, "fit-5"),
    ]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, statement, "ofx"
    )
    assert (imported, skipped) == (1, 4)
    landed = (
        (
            await session.execute(
                select(Transaction.description).where(
                    Transaction.account_id == test_account.id, Transaction.source != "sync"
                )
            )
        )
        .scalars()
        .all()
    )
    assert landed == ["Mercado Exemplo - NuPay"]


@pytest.mark.asyncio
async def test_a_refund_does_not_take_the_feed_row_of_its_charge(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    test_account.type = "credit_card"
    session.add(_feed_row(test_user, test_workspace, test_account, "Padaria Exemplo", "debit", 5))
    await session.commit()
    imported, _, _, _ = await import_transactions(
        session,
        test_workspace.id,
        test_user.id,
        test_account.id,
        [_statement_row("Padaria Exemplo - NuPay", "credit", 5, "fit-1")],
        "ofx",
    )
    assert imported == 1


@pytest.mark.asyncio
async def test_a_reversal_on_a_checking_account_is_not_the_credit_it_reverses(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    assert test_account.type != "credit_card"
    session.add(_feed_row(test_user, test_workspace, test_account, "Pix", "credit", 10))
    await session.commit()
    imported, _, _, _ = await import_transactions(
        session,
        test_workspace.id,
        test_user.id,
        test_account.id,
        [_statement_row("Estorno de Pix", "credit", 11, "fit-1")],
        "ofx",
    )
    assert imported == 1


@pytest.mark.asyncio
async def test_two_iof_charges_take_one_feed_row_each(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    test_account.type = "credit_card"
    for day in (7, 8):
        session.add(
            _feed_row(
                test_user, test_workspace, test_account, "IOF de compra internacional", "debit", day
            )
        )
    await session.commit()
    statement = [
        _statement_row('IOF de "Loja Exterior"', "debit", 7, "fit-1"),
        _statement_row('IOF de "Outra Loja"', "debit", 8, "fit-2"),
        _statement_row('IOF de "Terceira Loja"', "debit", 8, "fit-3"),
    ]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, statement, "ofx"
    )
    assert (imported, skipped) == (1, 2)


@pytest.mark.asyncio
async def test_a_quoted_iof_does_not_take_another_purchases_quoted_iof(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """A synced row a rule relabeled keeps its quoted text: the IOF of another
    purchase, same amount and day, is not taken for it."""
    test_account.type = "credit_card"
    session.add(
        _feed_row(test_user, test_workspace, test_account, 'IOF de "Loja Exterior"', "debit", 7)
    )
    await session.commit()
    imported, _, _, _ = await import_transactions(
        session,
        test_workspace.id,
        test_user.id,
        test_account.id,
        [_statement_row('IOF de "Outra Loja"', "debit", 7, "fit-1")],
        "ofx",
    )
    assert imported == 1
