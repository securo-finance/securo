"""Money and promises, brought together against a real database.

The engine's own tests prove what it decides. These prove the half that
loads candidates and writes the result: including the direction that is
easy to forget: an invoice issued *after* the money arrived.
"""
import uuid
from unittest.mock import patch
from datetime import date, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.invoice import Invoice, InvoiceAllocation
from app.models.payee import Payee
from app.models.transaction import Transaction
from app.schemas.recurring_transaction import RecurringTransactionCreate
from app.services import (
    invoice_service,
    reconciliation_policy,
    reconciliation_rule_service,
    reconciliation_service,
)
from app.services.recurring_transaction_service import create_recurring_transaction

TODAY = date.today()


@pytest_asyncio.fixture
async def business_ws(client: AsyncClient, auth_headers) -> dict:
    resp = await client.post(
        "/api/workspaces",
        headers=auth_headers,
        json={"name": "Estudio", "kind": "business", "self_membership": True},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest_asyncio.fixture
async def biz_headers(auth_headers, business_ws) -> dict:
    return {**auth_headers, "X-Workspace-Id": business_ws["id"]}


@pytest_asyncio.fixture
async def account(session: AsyncSession, business_ws, test_user) -> Account:
    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=uuid.UUID(business_ws["id"]),
        name="Conta PJ",
        type="checking",
        currency="USD",
        balance=Decimal("0"),
    )
    session.add(acc)
    await session.commit()
    return acc


@pytest_asyncio.fixture
async def client_payee(session: AsyncSession, business_ws, test_user) -> Payee:
    payee = Payee(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=uuid.UUID(business_ws["id"]),
        name="Alpha Tecnologia",
    )
    session.add(payee)
    await session.commit()
    return payee


async def a_transaction(
    session: AsyncSession,
    account: Account,
    test_user,
    *,
    amount: Decimal = Decimal("3000.00"),
    kind: str = "credit",
    when: date = TODAY,
    description: str = "PIX RECEBIDO ALPHA",
    payee_id: uuid.UUID | None = None,
    source: str = "sync",
) -> Transaction:
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=account.workspace_id,
        account_id=account.id,
        description=description,
        amount=amount,
        currency="USD",
        date=when,
        type=kind,
        source=source,
        payee_id=payee_id,
    )
    session.add(tx)
    await session.commit()
    return tx


async def an_invoice(
    client: AsyncClient,
    headers: dict,
    *,
    total: str = "3000.00",
    due: date | None = None,
    payee_id: uuid.UUID | None = None,
    direction: str = "receivable",
    as_draft: bool = False,
    installments: list[tuple[date, str]] | None = None,
) -> dict:
    payload: dict = {
        "total": total,
        "due_date": str(due or TODAY),
        "direction": direction,
        "as_draft": as_draft,
    }
    if installments:
        payload["installments"] = [
            {"due_date": str(when), "amount": amount} for when, amount in installments
        ]
    if payee_id:
        payload["payee_id"] = str(payee_id)
    resp = await client.post("/api/invoices", headers=headers, json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _load(session: AsyncSession, invoice_id: str) -> Invoice:
    from sqlalchemy.orm import selectinload

    result = await session.execute(
        select(Invoice)
        .where(Invoice.id == uuid.UUID(invoice_id))
        .options(selectinload(Invoice.allocations), selectinload(Invoice.payee))
    )
    return result.unique().scalar_one()


# ---------------------------------------------------------------------------
# Money arriving against an invoice that already exists
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_clients_payment_settles_their_invoice_without_being_asked(
    client: AsyncClient, biz_headers, session: AsyncSession, account, client_payee, test_user
):
    """The tier that should carry the traffic: the payee is already on the
    transaction, so this is a lookup rather than a guess."""
    invoice = await an_invoice(client, biz_headers, payee_id=client_payee.id)
    tx = await a_transaction(session, account, test_user, payee_id=client_payee.id)

    applied = await reconciliation_service.match_incoming(
        session, account.workspace_id, [tx]
    )
    await session.commit()

    assert len(applied) == 1
    settled = await _load(session, invoice["id"])
    assert settled.allocations[0].transaction_id == tx.id
    assert settled.allocations[0].amount == Decimal("3000.00")
    # The rule that fired is recorded, not a generic "auto".
    assert settled.allocations[0].method == "same_client_exact"


@pytest.mark.asyncio
async def test_one_payment_never_settles_two_invoices(
    client: AsyncClient, biz_headers, session: AsyncSession, account, test_user
):
    """Re-matching money that already carries an allocation is how a
    ledger starts disagreeing with a bank.

    **One invoice, not two.** Two identical invoices are ambiguous, so a
    first pass over them links nothing and a second pass has nothing to
    re-link: the test would pass with the guard removed. One invoice makes
    the first pass succeed, which is the only state in which the guard
    has anything to do."""
    invoice = await an_invoice(client, biz_headers)
    tx = await a_transaction(session, account, test_user)

    first = await reconciliation_service.match_incoming(
        session, account.workspace_id, [tx]
    )
    await session.commit()
    again = await reconciliation_service.match_incoming(
        session, account.workspace_id, [tx]
    )
    await session.commit()

    # The first pass takes it; the second finds the money already spoken
    # for and leaves it alone.
    assert len(first) == 1 and again == []
    total = await session.execute(select(InvoiceAllocation))
    allocations = total.scalars().all()
    assert len(allocations) == 1
    assert str(allocations[0].invoice_id) == invoice["id"]


@pytest.mark.asyncio
async def test_half_the_money_is_not_taken_for_the_whole_invoice(
    client: AsyncClient, biz_headers, session: AsyncSession, account, client_payee, test_user
):
    """R$1.500 against a R$3.000 invoice is not evidence of anything. It
    could be an instalment, a different job, or a client paying the wrong
    amount, and the engine has no exact signal to tell those apart, so it
    takes none of them."""
    invoice = await an_invoice(client, biz_headers, payee_id=client_payee.id)
    half = await a_transaction(
        session, account, test_user, amount=Decimal("1500.00"), payee_id=client_payee.id
    )

    applied = await reconciliation_service.match_incoming(
        session, account.workspace_id, [half]
    )
    await session.commit()

    assert applied == []
    assert (await _load(session, invoice["id"])).allocations == []


@pytest.mark.asyncio
async def test_the_rest_of_an_instalment_matches_what_is_left(
    client: AsyncClient, biz_headers, session: AsyncSession, account, client_payee, test_user
):
    """Once a person books the first half, the second is exact again:
    because a candidate's amount is its **balance**, not its total. This
    is what makes a market that pays in parts reconcilable at all: each
    settlement narrows the target for the next one."""
    invoice = await an_invoice(client, biz_headers, payee_id=client_payee.id)
    first = await a_transaction(
        session, account, test_user, amount=Decimal("1500.00"), payee_id=client_payee.id
    )
    booked = await _load(session, invoice["id"])
    await invoice_service.allocate(
        session, booked, first.id, amount=Decimal("1500.00"), method="manual"
    )
    await session.commit()

    rest = await a_transaction(
        session, account, test_user, amount=Decimal("1500.00"), payee_id=client_payee.id
    )
    applied = await reconciliation_service.match_incoming(
        session, account.workspace_id, [rest]
    )
    await session.commit()

    assert len(applied) == 1
    settled = await _load(session, invoice["id"])
    assert sum(a.amount for a in settled.allocations) == Decimal("3000.00")
    assert {a.method for a in settled.allocations} == {"manual", "same_client_exact"}


@pytest.mark.asyncio
async def test_a_supplier_payment_settles_a_bill(
    client: AsyncClient, biz_headers, session: AsyncSession, account, client_payee, test_user
):
    """A payable is settled by money going out, and by the same
    strategies. The node is named for the object, not the direction."""
    bill = await an_invoice(
        client, biz_headers, direction="payable", payee_id=client_payee.id
    )
    payment = await a_transaction(
        session, account, test_user, kind="debit",
        description="PAGAMENTO ALPHA", payee_id=client_payee.id,
    )

    applied = await reconciliation_service.match_incoming(
        session, account.workspace_id, [payment]
    )
    await session.commit()

    assert len(applied) == 1
    settled = await _load(session, bill["id"])
    assert settled.allocations[0].transaction_id == payment.id


@pytest.mark.asyncio
async def test_money_leaving_never_settles_a_receivable(
    client: AsyncClient, biz_headers, session: AsyncSession, account, client_payee, test_user
):
    await an_invoice(client, biz_headers, payee_id=client_payee.id)
    outflow = await a_transaction(
        session, account, test_user, kind="debit", payee_id=client_payee.id
    )

    applied = await reconciliation_service.match_incoming(
        session, account.workspace_id, [outflow]
    )
    assert applied == []


@pytest.mark.asyncio
async def test_a_generated_placeholder_is_not_money(
    client: AsyncClient, biz_headers, session: AsyncSession, account, client_payee, test_user
):
    """It is a promise. Settling a debt with another debt is what the
    scope rule exists to prevent."""
    await an_invoice(client, biz_headers, payee_id=client_payee.id)
    placeholder = await a_transaction(
        session, account, test_user, payee_id=client_payee.id, source="recurring"
    )

    applied = await reconciliation_service.match_incoming(
        session, account.workspace_id, [placeholder]
    )
    assert applied == []


@pytest.mark.asyncio
async def test_an_invoice_in_another_workspace_is_never_a_candidate(
    client: AsyncClient, auth_headers, biz_headers, session: AsyncSession,
    account, test_user,
):
    """The workspace boundary is not a filter anyone may forget."""
    other = await client.post(
        "/api/workspaces",
        headers=auth_headers,
        json={"name": "Outro", "kind": "business", "self_membership": True},
    )
    other_headers = {**auth_headers, "X-Workspace-Id": other.json()["id"]}
    await an_invoice(client, other_headers)

    tx = await a_transaction(session, account, test_user)
    applied = await reconciliation_service.match_incoming(
        session, account.workspace_id, [tx]
    )
    assert applied == []


@pytest.mark.asyncio
async def test_a_payment_typed_in_by_hand_settles_its_invoice(
    client: AsyncClient, biz_headers, session: AsyncSession, account, client_payee, test_user
):
    """Through the endpoint, not the service. Someone who reconciles by
    typing the Pix in should not then have to go and link it: that is the
    manual work the feature exists to remove, and leaving this path out
    would remove it only for people whose bank happens to be connected."""
    invoice = await an_invoice(client, biz_headers, payee_id=client_payee.id)

    resp = await client.post(
        "/api/transactions",
        headers=biz_headers,
        json={
            "description": "PIX RECEBIDO ALPHA",
            "amount": "3000.00",
            "currency": "USD",
            "date": str(TODAY),
            "type": "credit",
            "account_id": str(account.id),
            "payee_id": str(client_payee.id),
        },
    )
    assert resp.status_code in (200, 201), resp.text

    settled = await _load(session, invoice["id"])
    assert len(settled.allocations) == 1
    assert settled.allocations[0].method == "same_client_exact"


# ---------------------------------------------------------------------------
# The direction that is easy to forget
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_an_invoice_issued_after_the_payment_finds_it(
    client: AsyncClient, biz_headers, session: AsyncSession, account, client_payee, test_user
):
    """The common Brazilian case: the client pays, and the nota follows
    days later. Nothing about the money changed, so nothing would ever
    re-examine it: this is the pass that does."""
    paid = await a_transaction(
        session, account, test_user,
        when=TODAY - timedelta(days=6), payee_id=client_payee.id,
    )

    invoice = await an_invoice(client, biz_headers, payee_id=client_payee.id)
    settled = await _load(session, invoice["id"])

    assert len(settled.allocations) == 1
    assert settled.allocations[0].transaction_id == paid.id


@pytest.mark.asyncio
async def test_money_from_a_payer_we_cannot_name_is_left_alone(
    client: AsyncClient, biz_headers, session: AsyncSession, account, test_user
):
    """Backwards, an exact amount is not enough. The money already had a
    life of its own (a refund, a transfer, another job), and claiming it
    for a document written afterwards is a guess. Forward, the same
    payment links, because there the promise came first."""
    await a_transaction(session, account, test_user, when=TODAY - timedelta(days=6))

    invoice = await an_invoice(client, biz_headers)
    assert (await _load(session, invoice["id"])).allocations == []


@pytest.mark.asyncio
async def test_two_payments_that_fit_equally_well_settle_nothing(
    client: AsyncClient, biz_headers, session: AsyncSession, account, client_payee, test_user
):
    """Taking the most recent of two identical payments would invent
    certainty exactly where the forward direction refuses to."""
    for days in (3, 6):
        await a_transaction(
            session, account, test_user,
            when=TODAY - timedelta(days=days), payee_id=client_payee.id,
        )

    invoice = await an_invoice(client, biz_headers, payee_id=client_payee.id)
    assert (await _load(session, invoice["id"])).allocations == []


@pytest.mark.asyncio
async def test_the_look_back_stops_at_the_window(
    client: AsyncClient, biz_headers, session: AsyncSession, account, client_payee, test_user
):
    """Bounded so issuing an invoice never scans a year of a busy
    account, and because money from six months ago is not this
    invoice's."""
    await a_transaction(
        session, account, test_user,
        when=TODAY - timedelta(days=200), payee_id=client_payee.id,
    )
    invoice = await an_invoice(client, biz_headers, payee_id=client_payee.id)
    loaded = await _load(session, invoice["id"])

    assert await reconciliation_service.match_for_invoice(session, loaded) is None


@pytest.mark.asyncio
async def test_a_draft_looks_back_at_nothing(
    client: AsyncClient, biz_headers, session: AsyncSession, account, client_payee, test_user
):
    """A draft is not owed yet. Settling one would claim a document that
    was never issued had been paid."""
    await a_transaction(session, account, test_user, payee_id=client_payee.id)
    draft = await an_invoice(
        client, biz_headers, payee_id=client_payee.id, as_draft=True
    )
    loaded = await _load(session, draft["id"])
    assert loaded.status == "draft"

    assert await reconciliation_service.match_for_invoice(session, loaded) is None


# ---------------------------------------------------------------------------
# Installments: each one is a promise of its own amount and date
# ---------------------------------------------------------------------------
THREE_PARTS = [
    (TODAY, "1000.00"),
    (TODAY + timedelta(days=60), "1000.00"),
    (TODAY + timedelta(days=120), "1000.00"),
]


@pytest.mark.asyncio
async def test_each_installment_settles_as_it_arrives(
    client: AsyncClient, biz_headers, session: AsyncSession, account, client_payee, test_user
):
    """The regression this exists for: an installment used to be compared
    with the whole balance, so 1000 against 3000 was never exact and
    every installment waited for a person."""
    invoice = await an_invoice(
        client, biz_headers, payee_id=client_payee.id, installments=THREE_PARTS
    )
    for n in (1, 2):
        tx = await a_transaction(
            session, account, test_user, amount=Decimal("1000.00"), payee_id=client_payee.id,
            when=TODAY + timedelta(days=60 * (n - 1)),
        )
        applied = await reconciliation_service.match_incoming(session, account.workspace_id, [tx])
        await session.commit()
        assert len(applied) == 1, f"installment {n} was not matched"

    settled = await _load(session, invoice["id"])
    assert sum(a.amount for a in settled.allocations) == Decimal("2000.00")
    assert invoice_service.first_unpaid_due(settled) == TODAY + timedelta(days=120)


@pytest.mark.asyncio
async def test_two_installments_paid_at_once_settle_both(
    client: AsyncClient, biz_headers, session: AsyncSession, account, client_payee, test_user
):
    invoice = await an_invoice(
        client, biz_headers, payee_id=client_payee.id, installments=THREE_PARTS
    )
    tx = await a_transaction(
        session, account, test_user, amount=Decimal("2000.00"), payee_id=client_payee.id
    )
    applied = await reconciliation_service.match_incoming(session, account.workspace_id, [tx])
    await session.commit()

    assert len(applied) == 1
    assert applied[0].amount == Decimal("2000.00")
    settled = await _load(session, invoice["id"])
    assert invoice_service.first_unpaid_due(settled) == TODAY + timedelta(days=120)


@pytest.mark.asyncio
async def test_an_amount_that_closes_no_installment_is_not_taken(
    client: AsyncClient, biz_headers, session: AsyncSession, account, client_payee, test_user
):
    invoice = await an_invoice(
        client, biz_headers, payee_id=client_payee.id, installments=THREE_PARTS
    )
    tx = await a_transaction(
        session, account, test_user, amount=Decimal("1500.00"), payee_id=client_payee.id
    )
    applied = await reconciliation_service.match_incoming(session, account.workspace_id, [tx])
    await session.commit()

    assert applied == []
    assert (await _load(session, invoice["id"])).allocations == []


@pytest.mark.asyncio
async def test_an_upfront_paid_before_the_invoice_is_found(
    client: AsyncClient, biz_headers, session: AsyncSession, account, client_payee, test_user
):
    """The client pays the first installment, the invoice is written
    afterwards. Its due date is the last installment, four months out;
    looking back from there used to start the window after the payment."""
    paid = await a_transaction(
        session, account, test_user, amount=Decimal("1000.00"),
        when=TODAY - timedelta(days=6), payee_id=client_payee.id,
    )
    invoice = await an_invoice(
        client, biz_headers, payee_id=client_payee.id, installments=THREE_PARTS
    )
    settled = await _load(session, invoice["id"])

    assert len(settled.allocations) == 1
    assert settled.allocations[0].transaction_id == paid.id
    assert settled.allocations[0].amount == Decimal("1000.00")


@pytest.mark.asyncio
async def test_linking_by_hand_answers_the_pending_suggestion(
    client: AsyncClient, biz_headers, session: AsyncSession, account, client_payee, test_user
):
    """A short installment payment is offered as a suggestion. When the
    person links it themselves (the "mark as paid" dialog, recording the
    difference), the suggestion used to stay pending, still offering a
    link that already existed."""
    from app.models.reconciliation import ReconciliationSuggestion

    invoice = await an_invoice(
        client, biz_headers, payee_id=client_payee.id, installments=THREE_PARTS
    )
    short = await a_transaction(
        session, account, test_user, amount=Decimal("985.00"), payee_id=client_payee.id
    )
    applied = await reconciliation_service.match_incoming(session, account.workspace_id, [short])
    await session.commit()
    assert applied == []

    short_id = short.id

    def pending():
        return select(ReconciliationSuggestion.status).where(
            ReconciliationSuggestion.transaction_id == short_id,
            ReconciliationSuggestion.expectation_id == uuid.UUID(invoice["id"]),
        )

    assert list((await session.execute(pending())).scalars().all()) == ["pending"]

    resp = await client.post(
        f"/api/invoices/{invoice['id']}/allocations", headers=biz_headers,
        json={"transaction_id": str(short_id)},
    )
    assert resp.status_code == 201, resp.text

    session.expire_all()
    assert list((await session.execute(pending())).scalars().all()) == ["accepted"]
    queue = await client.get("/api/reconciliation/suggestions", headers=biz_headers)
    assert queue.status_code == 200, queue.text
    assert all(str(short_id) not in str(item) for item in queue.json())


async def _tolerant_bills(session, account, test_user, descriptions: list[str]):
    """Bills of about 18.43 on `account`, in a workspace that lets one match a
    charge within 5% and link on it."""
    await reconciliation_rule_service.upsert_override(
        session, account.workspace_id, test_user.id,
        reconciliation_policy.MATCH_RECURRING["node"], "same_account_exact",
        {"when": {"amount": {"match": "tolerance", "percent": "5"},
                  "unique_candidate": True}},
    )
    return [
        await create_recurring_transaction(
            session, account.workspace_id, test_user.id,
            RecurringTransactionCreate(
                description=description, amount=Decimal("18.43") + Decimal(i) / 10,
                currency="USD", type="debit", frequency="monthly",
                start_date=TODAY, account_id=account.id,
            ),
        )
        for i, description in enumerate(descriptions)
    ]


async def _pending_for(session, transaction_id):
    from app.models.reconciliation import ReconciliationSuggestion

    result = await session.execute(
        select(ReconciliationSuggestion.expectation_id).where(
            ReconciliationSuggestion.transaction_id == transaction_id,
            ReconciliationSuggestion.status == "pending",
        )
    )
    return set(result.scalars().all())


@pytest.mark.asyncio
async def test_several_bills_within_tolerance_become_a_question(
    business_ws, session: AsyncSession, account, test_user
):
    """Each bill would link on its own, but the rule asks for a single
    candidate and there are two. Nothing is linked, so the charge has to be
    offered to the person rather than left unexplained."""
    bills = await _tolerant_bills(
        session, account, test_user, ["Hosting Plan", "Hosting Plan Pro"]
    )
    charge = await a_transaction(
        session, account, test_user, amount=Decimal("18.71"), kind="debit",
        description="HOSTING PLAN",
    )
    charge_id = charge.id

    await reconciliation_service.match_incoming(session, account.workspace_id, [charge])
    await session.commit()

    assert await _pending_for(session, charge_id) == {bill.id for bill in bills}


@pytest.mark.asyncio
async def test_a_single_bill_within_tolerance_is_not_suggested(
    business_ws, session: AsyncSession, account, test_user
):
    """One fit is not ambiguous: it is the linking pass's to make, and this
    pass keeps leaving it alone."""
    await _tolerant_bills(session, account, test_user, ["Hosting Plan"])
    charge = await a_transaction(
        session, account, test_user, amount=Decimal("18.71"), kind="debit",
        description="HOSTING PLAN",
    )
    charge_id = charge.id

    await reconciliation_service.match_incoming(session, account.workspace_id, [charge])
    await session.commit()

    assert await _pending_for(session, charge_id) == set()


async def _payee_bill(
    session, account, test_user, client_payee, *, description="Synthetic utility bill", **overrides,
):
    return await create_recurring_transaction(
        session, account.workspace_id, test_user.id,
        RecurringTransactionCreate(
            description=description, amount=Decimal("100.00"),
            currency="USD", type="debit", frequency="monthly", start_date=TODAY,
            account_id=account.id, payee_id=client_payee.id,
            amount_tolerance_percent=Decimal("5"), **overrides,
        ),
    )


@pytest.mark.asyncio
async def test_expected_payee_outside_tolerance_is_suggested_and_follows_on_accept(
    client, biz_headers, session, account, test_user, client_payee,
):
    bill = await _payee_bill(
        session, account, test_user, client_payee, follow_last_amount=True,
    )
    bill.amount_primary = Decimal("90.00")
    bill.fx_rate_used = Decimal("0.9")
    placeholder = await a_transaction(
        session, account, test_user, amount=Decimal("100.00"), kind="debit",
        description=bill.description, source="recurring",
    )
    placeholder.recurring_transaction_id = bill.id
    placeholder.notes = "Synthetic retained note"
    # Far beyond tolerance and with a generic bank description: identity
    # warrants asking, never an automatic link or a silent rejection.
    charge = await a_transaction(
        session, account, test_user, amount=Decimal("240.00"), kind="debit",
        description="PAYMENT", payee_id=client_payee.id,
    )
    await reconciliation_service.match_incoming(session, account.workspace_id, [charge])
    await session.commit()
    assert await _pending_for(session, charge.id) == {bill.id}
    assert charge.recurring_transaction_id is None
    assert bill.amount == Decimal("100.00")

    # Generation has already moved beyond the occurrence being accepted.
    from app.services.recurring_transaction_service import _advance_date

    bill.next_occurrence = _advance_date(TODAY, bill.frequency, intended_day=TODAY.day)
    next_occurrence = bill.next_occurrence
    await session.commit()
    queue = await client.get("/api/reconciliation/suggestions", headers=biz_headers)
    assert queue.status_code == 200, queue.text
    suggestion = next(row for row in queue.json() if row["expectation_id"] == str(bill.id))
    assert suggestion["scores"]["amount_exact"] is False
    assert Decimal(suggestion["scores"]["amount_expected"]) == Decimal("100.00")
    assert Decimal(suggestion["scores"]["amount_moved"]) == Decimal("240.00")
    accepted = await client.post(
        f"/api/reconciliation/suggestions/{suggestion['id']}/accept", headers=biz_headers,
    )
    assert accepted.status_code == 200, accepted.text
    await session.refresh(bill)
    await session.refresh(charge)
    assert charge.recurring_transaction_id == bill.id
    assert bill.amount == Decimal("240.00")
    assert bill.next_occurrence == next_occurrence
    assert bill.amount_primary is None
    assert bill.fx_rate_used is None
    await session.refresh(placeholder)
    assert placeholder.is_ignored is True
    assert placeholder.notes == "Synthetic retained note"


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["amount", "currency"])
async def test_accepting_refuses_a_charge_edited_since_the_question(
    client, biz_headers, session, account, test_user, client_payee, edit,
):
    """The person agreed to the amount the queue showed, not to a new one."""
    bill = await _payee_bill(session, account, test_user, client_payee, follow_last_amount=True)
    charge = await a_transaction(
        session, account, test_user, amount=Decimal("240.00"), kind="debit",
        description="PAYMENT", payee_id=client_payee.id,
    )
    await reconciliation_service.match_incoming(session, account.workspace_id, [charge])
    await session.commit()
    queue = await client.get("/api/reconciliation/suggestions", headers=biz_headers)
    suggestion = next(row for row in queue.json() if row["expectation_id"] == str(bill.id))

    if edit == "amount":
        charge.amount = Decimal("2400.00")
    else:
        charge.currency = "EUR"
    await session.commit()
    refused = await client.post(
        f"/api/reconciliation/suggestions/{suggestion['id']}/accept", headers=biz_headers,
    )

    assert refused.status_code == 400, refused.text
    assert refused.json()["detail"]["code"] == "suggestion_stale"
    await session.refresh(bill)
    await session.refresh(charge)
    assert charge.recurring_transaction_id is None
    assert bill.amount == Decimal("100.00")
    assert await _pending_for(session, charge.id) == {bill.id}


@pytest.mark.asyncio
async def test_accepting_waits_for_a_pending_charge_to_post(
    session, account, test_user, client_payee,
):
    """A hold the bank may still withdraw must not hide the bill's entry."""
    bill = await _payee_bill(session, account, test_user, client_payee, follow_last_amount=True)
    placeholder = await a_transaction(
        session, account, test_user, amount=Decimal("100.00"), kind="debit",
        description=bill.description, source="recurring",
    )
    placeholder.recurring_transaction_id = bill.id
    charge = await a_transaction(
        session, account, test_user, amount=Decimal("240.00"), kind="debit",
        description="PAYMENT", payee_id=client_payee.id,
    )
    charge.status = "pending"
    await session.flush()

    with pytest.raises(invoice_service.InvoiceError) as refused:
        await reconciliation_service.accept_recurring(session, account.workspace_id, bill.id, charge.id)

    assert refused.value.code == "charge_pending"
    assert charge.recurring_transaction_id is None
    assert placeholder.is_ignored is False
    assert bill.amount == Decimal("100.00")


@pytest.mark.asyncio
@pytest.mark.parametrize("different_payee", [True, False])
async def test_outside_tolerance_requires_the_expected_payee(
    session, account, test_user, client_payee, different_payee,
):
    bill = await _payee_bill(session, account, test_user, client_payee)
    payee_id = None
    if different_payee:
        other = Payee(user_id=test_user.id, workspace_id=account.workspace_id, name="Synthetic other payee")
        session.add(other)
        await session.flush()
        payee_id = other.id
    charge = await a_transaction(
        session, account, test_user, amount=Decimal("240.00"), kind="debit",
        description=bill.description, payee_id=payee_id,
    )
    await reconciliation_service.match_incoming(session, account.workspace_id, [charge])
    assert await _pending_for(session, charge.id) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("restriction", ["disabled", "amount_cap", "date"])
async def test_payee_suggestions_preserve_workspace_limits(
    session, account, test_user, client_payee, restriction,
):
    bill = await _payee_bill(session, account, test_user, client_payee)
    config = {"enabled": False} if restriction == "disabled" else (
        {"when": {"amount": {"max": "150"}}} if restriction == "amount_cap" else {}
    )
    if config:
        await reconciliation_rule_service.upsert_override(
            session, account.workspace_id, test_user.id,
            reconciliation_policy.MATCH_RECURRING["node"], "same_account_exact", config,
        )
    charge = await a_transaction(
        session, account, test_user, amount=Decimal("240.00"), kind="debit",
        description="PAYMENT", payee_id=client_payee.id,
        when=TODAY + timedelta(days=15) if restriction == "date" else TODAY,
    )
    await reconciliation_service.match_incoming(session, account.workspace_id, [charge])
    assert await _pending_for(session, charge.id) == set()
    assert bill.amount == Decimal("100.00")


@pytest.mark.asyncio
async def test_accept_recurring_rechecks_payee_after_suggestion(
    session, account, test_user, client_payee,
):
    bill = await _payee_bill(session, account, test_user, client_payee, follow_last_amount=True)
    charge = await a_transaction(
        session, account, test_user, amount=Decimal("240.00"), kind="debit",
        description="PAYMENT", payee_id=None,
    )
    with pytest.raises(invoice_service.InvoiceError, match="changed since we asked"):
        await reconciliation_service.accept_recurring(session, account.workspace_id, bill.id, charge.id)
    assert charge.recurring_transaction_id is None
    assert bill.amount == Decimal("100.00")


@pytest.mark.asyncio
async def test_expected_payee_equal_amount_bills_go_to_review(
    session, account, test_user, client_payee,
):
    bills = [
        await create_recurring_transaction(
            session, account.workspace_id, test_user.id,
            RecurringTransactionCreate(
                description=name, amount=Decimal("100"), currency="USD",
                type="debit", frequency="monthly", start_date=TODAY,
                account_id=account.id, payee_id=client_payee.id,
            ),
        )
        for name in ("Basic plan", "Pro plan")
    ]
    charge = await a_transaction(
        session, account, test_user, amount=Decimal("100"), kind="debit",
        description="Pro plan", payee_id=client_payee.id,
    )
    from app.services.recurring_match_service import find_bill_for_incoming

    assert await find_bill_for_incoming(
        session, test_user.id, account.id, charge.amount, charge.currency,
        charge.type, charge.date, charge.description, payee_id=client_payee.id,
    ) is None
    await reconciliation_service.match_incoming(session, account.workspace_id, [charge])
    assert await _pending_for(session, charge.id) == {bill.id for bill in bills}


@pytest.mark.asyncio
async def test_accept_recurring_refuses_when_a_placeholder_appears_before_the_bill_lock(
    session, account, test_user, client_payee,
):
    """Generation committing a placeholder for the occurrence between the row
    read and the bill lock must not leave both rows counted (#2399)."""
    from app.services.recurring_transaction_service import nearest_occurrence

    bill = await _payee_bill(session, account, test_user, client_payee, follow_last_amount=True)
    charge = await a_transaction(
        session, account, test_user, amount=Decimal("240.00"), kind="debit",
        description="PAYMENT", payee_id=client_payee.id,
    )
    _, occurrence = nearest_occurrence(bill, charge.date, include_past=True)
    original_scalars = session.scalars
    injected: list[Transaction] = []

    async def scalars_then_generate(*args, **kwargs):
        result = await original_scalars(*args, **kwargs)
        if not injected:
            rows = list(result)
            placeholder = Transaction(
                user_id=test_user.id, workspace_id=account.workspace_id, account_id=account.id,
                description=bill.description, amount=bill.amount, currency=bill.currency,
                type=bill.type, date=occurrence, source="recurring", status="posted",
                recurring_transaction_id=bill.id,
            )
            session.add(placeholder)
            await session.flush()
            injected.append(placeholder)
            return rows
        return result

    with patch.object(session, "scalars", side_effect=scalars_then_generate):
        with pytest.raises(invoice_service.InvoiceError, match="changed since we asked"):
            await reconciliation_service.accept_recurring(session, account.workspace_id, bill.id, charge.id)
    assert charge.recurring_transaction_id is None
    assert injected[0].is_ignored is False

    # The retry reads the placeholder first, locks it in order and ignores it.
    await reconciliation_service.accept_recurring(session, account.workspace_id, bill.id, charge.id)
    assert charge.recurring_transaction_id == bill.id
    assert injected[0].is_ignored is True


async def _paid_occurrence(session, account, test_user, client_payee):
    """A followed bill whose occurrence today already has its real charge."""
    bill = await _payee_bill(session, account, test_user, client_payee, follow_last_amount=True)
    paid = await a_transaction(
        session, account, test_user, amount=Decimal("100.00"), kind="debit",
        description="PAYMENT", payee_id=client_payee.id,
    )
    paid.recurring_transaction_id = bill.id
    await session.flush()
    return bill


@pytest.mark.asyncio
async def test_a_paid_occurrence_is_not_suggested_again(
    session, account, test_user, client_payee,
):
    bill = await _paid_occurrence(session, account, test_user, client_payee)
    other = await a_transaction(
        session, account, test_user, amount=Decimal("240.00"), kind="debit",
        description="PAYMENT", payee_id=client_payee.id,
    )
    await reconciliation_service.match_incoming(session, account.workspace_id, [other])
    assert await _pending_for(session, other.id) == set()
    assert bill.amount == Decimal("100.00")


@pytest.mark.asyncio
async def test_paid_occurrences_are_read_once_per_batch_not_per_charge_and_bill(
    session, account, test_user, client_payee,
):
    bills = [await _paid_occurrence(session, account, test_user, client_payee)]
    for n in range(2):
        bills.append(await _payee_bill(
            session, account, test_user, client_payee, description=f"Synthetic bill {n}",
        ))
    others = [
        await a_transaction(
            session, account, test_user, amount=Decimal("240.00"), kind="debit",
            description="PAYMENT", payee_id=client_payee.id,
        )
        for _ in range(3)
    ]

    lookups = 0
    execute, scalars = session.execute, session.scalars

    def counting(call):
        async def wrapped(statement, *args, **kwargs):
            nonlocal lookups
            text = str(statement)
            if "FROM transactions" in text and "transactions.is_ignored IS false" in text and (
                "transactions.recurring_transaction_id" in text.split("WHERE", 1)[-1]
            ):
                lookups += 1
            return await call(statement, *args, **kwargs)
        return wrapped

    with patch.object(session, "execute", counting(execute)), patch.object(
        session, "scalars", counting(scalars)
    ):
        await reconciliation_service.match_incoming(session, account.workspace_id, others)

    # One lookup for 3 charges x 3 bills, not one per pair.
    assert lookups == 1
    for other in others:
        assert bills[0].id not in await _pending_for(session, other.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("day", [date(4, 1, 1), date(9999, 6, 1)])
async def test_a_charge_dated_near_the_ends_of_the_calendar_is_still_matched(
    session, account, test_user, client_payee, day,
):
    """The bill is on another account, so nothing about it is asked, but its
    paid occurrences are still read around the charge's date."""
    elsewhere = await _payee_bill(session, account, test_user, client_payee)
    elsewhere.account_id = None
    charge = await a_transaction(
        session, account, test_user, amount=Decimal("240.00"), kind="debit",
        description="PAYMENT", when=day,
    )

    await reconciliation_service.match_incoming(session, account.workspace_id, [charge])

    assert await _pending_for(session, charge.id) == set()


@pytest.mark.asyncio
async def test_accept_recurring_refuses_an_occurrence_paid_after_the_suggestion(
    session, account, test_user, client_payee,
):
    bill = await _payee_bill(session, account, test_user, client_payee, follow_last_amount=True)
    suggested = await a_transaction(
        session, account, test_user, amount=Decimal("240.00"), kind="debit",
        description="PAYMENT", payee_id=client_payee.id,
    )
    await reconciliation_service.match_incoming(session, account.workspace_id, [suggested])
    assert await _pending_for(session, suggested.id) == {bill.id}

    # The occurrence is paid by another charge before the suggestion is accepted.
    paid = await a_transaction(
        session, account, test_user, amount=Decimal("100.00"), kind="debit",
        description="PAYMENT", payee_id=client_payee.id,
    )
    paid.recurring_transaction_id = bill.id
    await session.flush()

    with pytest.raises(invoice_service.InvoiceError, match="changed since we asked"):
        await reconciliation_service.accept_recurring(session, account.workspace_id, bill.id, suggested.id)
    assert suggested.recurring_transaction_id is None
    assert bill.amount == Decimal("100.00")
