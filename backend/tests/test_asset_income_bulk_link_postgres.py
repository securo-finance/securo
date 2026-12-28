"""What a bulk link locks, and in which order, against real PostgreSQL."""

import asyncio
import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import select, text

from app.models.account import Account
from app.models.asset import Asset
from app.models.asset_income import AssetIncome
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.services import asset_income_service

LOW = uuid.UUID("00000000-0000-4000-8000-000000000001")
HIGH = uuid.UUID("ffffffff-ffff-4fff-bfff-ffffffffffff")
FOREIGN = uuid.UUID("00000000-0000-4000-8000-000000000000")


async def test_credits_are_locked_in_id_order_and_only_in_the_workspace(postgres_sessions):
    async with postgres_sessions() as session:
        user = User(id=uuid.uuid4(), email="bulk@example.com", hashed_password="x")
        session.add(user)
        await session.flush()
        own, other = (
            Workspace(id=uuid.uuid4(), name=name, kind="personal", created_by_user_id=user.id)
            for name in ("Own", "Other")
        )
        session.add_all([own, other])
        await session.flush()
        asset = Asset(
            id=uuid.uuid4(), user_id=user.id, workspace_id=own.id, name="Acme", type="stock",
            currency="BRL", valuation_method="manual",
        )
        session.add(asset)
        # Stored highest id first, so the order comes from the query.
        for tx_id, workspace in ((HIGH, own), (LOW, own), (FOREIGN, other)):
            account = Account(
                id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="Broker",
                type="checking", currency="BRL",
            )
            session.add(account)
            await session.flush()
            session.add(Transaction(
                id=tx_id, user_id=user.id, workspace_id=workspace.id, account_id=account.id,
                description="Dividend", amount=Decimal("10"), currency="BRL", date=date(2026, 10, 10),
                type="credit", source="manual", status="posted",
            ))
            await session.flush()
        await session.commit()
        own_id, asset_id = own.id, asset.id

    async def _link():
        async with postgres_sessions() as session:
            linked = await asset_income_service.link_credits(
                session, own_id, asset_id, [HIGH, LOW, FOREIGN], "dividend"
            )
            await session.commit()
            return linked

    def _lock(tx_id):
        return select(Transaction.id).where(Transaction.id == tx_id).with_for_update()

    async with postgres_sessions() as foreign, postgres_sessions() as edit:
        # Another workspace's row, held to the end: the link never waits for it.
        await foreign.execute(_lock(FOREIGN))
        await edit.execute(_lock(LOW))
        bulk = asyncio.create_task(_link())
        try:
            done, _ = await asyncio.wait({bulk}, timeout=1.5)
            assert not done
            # Waiting for the lower id it holds no higher one: no deadlock.
            await edit.execute(text("SET LOCAL lock_timeout = '500ms'"))
            await edit.execute(_lock(HIGH))
        finally:
            await edit.rollback()
        linked = await asyncio.wait_for(bulk, timeout=20)
        await foreign.rollback()

    assert (linked.updated, linked.skipped) == (2, 1)
    async with postgres_sessions() as session:
        assert set(await session.scalars(select(AssetIncome.cash_transaction_id))) == {HIGH, LOW}
