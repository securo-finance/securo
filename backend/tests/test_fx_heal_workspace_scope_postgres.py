"""The FX healers heal the same rows once they name their workspace (#2114).

`restamp_fallback_fx` and the backfill now add `workspace_id = <bound workspace>`
to their transactions query, so the planner can use the index instead of
scanning the whole table once per workspace. The policy already limited what
each pass could see, so the filter must change nothing a pass writes. Each test
runs the job twice on the same rows, once with the filter and once with it
replaced by `true()` (the query before #2114), and checks that both runs leave
every row the same. It also checks the rows were really converted, so two runs
that did nothing cannot pass as equal.
"""
import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import insert, select, true, update

from app.core.config import get_settings
from app.tasks import fx_backfill_tasks, fx_rate_tasks
from tests.test_row_security_postgres import A, B, TABLES, _row, _unchecked, stack  # noqa: F401  (fixture)

DAY = date(2026, 1, 1)
# Units of each currency per US dollar on DAY.
RATES = {"BRL": Decimal("5"), "EUR": Decimal("0.8")}
OWNER_CURRENCY = {A: "USD", B: "EUR"}
# One BRL 100 row in each workspace's owner currency, at the rates above.
HEALED = {A: Decimal("20.00"), B: Decimal("16.00")}


class _Engine:
    async def dispose(self):
        pass


async def _seed(stk):
    """In A (owner in USD) and B (owner in EUR), each on a BRL account: a BRL row
    never stamped, a BRL row stamped with the 1:1 fallback, a row in the owner's
    own currency at 1:1, and a JPY row with no rate to find. B's never-stamped
    row is also split with A's owner, so A can see it.

    Returns {row id: (workspace, kind)} and the seeded stamps of every row.
    """
    users, accounts, transactions = TABLES["users"], TABLES["accounts"], TABLES["transactions"]
    kinds: dict = {}
    async with _unchecked(stk) as session:
        for quote, rate in RATES.items():  # USD itself is 1
            await session.execute(insert(TABLES["fx_rates"]).values(**_row(
                TABLES["fx_rates"], base_currency="USD", quote_currency=quote, date=DAY,
                rate=rate, source="test",
            )))
        owners = {}
        for workspace, currency in OWNER_CURRENCY.items():
            owner = owners[workspace] = uuid.uuid4()
            await session.execute(insert(users).values(**_row(
                users, id=owner, email=f"{owner}@example.com",
                preferences={"currency_display": currency},
            )))
            await session.execute(insert(TABLES["workspaces"]).values(**_row(
                TABLES["workspaces"], id=workspace, kind="personal", default_currency=currency,
            )))
            account = _row(accounts, workspace_id=workspace, user_id=owner, type="checking", currency="BRL")
            await session.execute(insert(accounts).values(**account))
            for kind, currency_of_row, primary, fx in (
                ("never_stamped", "BRL", None, None),
                ("fallback", "BRL", Decimal("100"), Decimal("1")),
                ("own_currency", currency, Decimal("100"), Decimal("1")),
                ("no_rate", "JPY", None, None),
            ):
                row = _row(
                    transactions, workspace_id=workspace, user_id=owner, account_id=account["id"],
                    type="debit", amount=Decimal("100"), currency=currency_of_row, date=DAY,
                    amount_primary=primary, fx_rate_used=fx,
                )
                await session.execute(insert(transactions).values(**row))
                kinds[row["id"]] = (workspace, kind)
        shared = next(i for i, wk in kinds.items() if wk == (B, "never_stamped"))
        group = _row(TABLES["groups"], workspace_id=B, user_id=owners[B])
        member = _row(
            TABLES["group_members"], workspace_id=B, group_id=group["id"], linked_user_id=owners[A],
        )
        split = _row(
            TABLES["transaction_splits"], workspace_id=B, transaction_id=shared,
            group_member_id=member["id"],
        )
        for name, row in (("groups", group), ("group_members", member), ("transaction_splits", split)):
            await session.execute(insert(TABLES[name]).values(**row))
    return kinds, await _stamps(stk)


async def _stamps(stk) -> dict:
    table = TABLES["transactions"]
    async with stk.owner() as session:
        rows = (await session.execute(
            select(table.c.id, table.c.amount_primary, table.c.fx_rate_used, table.c.amount_account)
        )).all()
    return {row.id: (row.amount_primary, row.fx_rate_used, row.amount_account) for row in rows}


async def _restore(stk, stamps: dict) -> None:
    table = TABLES["transactions"]
    async with _unchecked(stk) as session:
        for row_id, (primary, fx, account) in stamps.items():
            await session.execute(update(table).where(table.c.id == row_id).values(
                amount_primary=primary, fx_rate_used=fx, amount_account=account,
            ))


async def _run_fallback():
    return await fx_rate_tasks._restamp_fallback_transactions()


async def _run_backfill():
    return (await fx_backfill_tasks._backfill_primary_amounts())["transactions"]


JOBS = {"restamp_fallback": (fx_rate_tasks, _run_fallback), "backfill": (fx_backfill_tasks, _run_backfill)}


@pytest.mark.parametrize("row_security_on", [True, False], ids=["row_security_on", "row_security_off"])
@pytest.mark.parametrize("job", list(JOBS))
async def test_naming_the_workspace_heals_the_same_rows(stack, monkeypatch, job, row_security_on):  # noqa: F811
    module, run = JOBS[job]
    kinds, seeded = await _seed(stack)
    monkeypatch.setattr(get_settings(), "row_security_enabled", row_security_on)
    # Off, the app connects as a role the policies do not limit: the owner here.
    monkeypatch.setattr(
        module, "_make_session_maker", lambda: (_Engine(), stack.app if row_security_on else stack.owner)
    )

    with monkeypatch.context() as before_2114:
        before_2114.setattr(module, "in_session_workspace", lambda _session, _column: true())
        healed_before = await run()
    stamps_before = await _stamps(stack)

    await _restore(stack, seeded)
    assert await _stamps(stack) == seeded
    healed_after = await run()
    stamps_after = await _stamps(stack)

    assert healed_after == healed_before
    assert stamps_after == stamps_before
    # Not vacuous: both BRL rows of each workspace were converted at a real
    # rate, and nothing else moved.
    assert healed_after == 4
    for row_id, (workspace, kind) in kinds.items():
        primary, fx, _account = stamps_after[row_id]
        if kind in ("never_stamped", "fallback"):
            assert primary == HEALED[workspace], (workspace, kind)
            assert fx == HEALED[workspace] / 100
        else:
            assert stamps_after[row_id] == seeded[row_id], (workspace, kind)
