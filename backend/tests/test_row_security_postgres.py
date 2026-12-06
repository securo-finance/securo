"""The workspace boundary as Postgres enforces it (ADR 0043).

Every test connects as a real restricted role, and seeds each covered table with
a row in workspace A and one in workspace B.
"""
import importlib
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Boolean, Date, DateTime, Integer, Numeric, String, event, func, insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.types import JSON, LargeBinary, Uuid

from app.agents.models import *  # noqa: F401,F403
from app.core import row_security
from app.core.config import get_settings
from app.core.database import Base, get_async_session
from app.main import app
from app.models import *  # noqa: F401,F403
from app.models.transaction import Transaction
from tests.test_workspace_boundary_schema import VIA_PARENT as BOUNDARY_VIA_PARENT

A, B = uuid.uuid4(), uuid.uuid4()
TABLES = dict(Base.metadata.tables)
COVERED = row_security.covered_tables(TABLES)


def test_every_workspace_table_is_covered_or_says_why():
    owned = {n for n, t in TABLES.items() if "workspace_id" in t.c}
    assert owned - row_security.NOT_COVERED.keys() <= set(COVERED)
    assert row_security.NOT_COVERED.keys() <= owned, "stale NOT_COVERED entry"
    assert {n: c for n, (c, _) in row_security.VIA_PARENT.items()} == BOUNDARY_VIA_PARENT
    for name, (column, parent) in row_security.VIA_PARENT.items():
        assert [fk.column.table.name for fk in TABLES[name].c[column].foreign_keys] == [parent]
        assert parent in COVERED


def _value(column):
    kind = column.type
    if isinstance(kind, Uuid):
        return uuid.uuid4()
    if isinstance(kind, Boolean):
        return False
    if isinstance(kind, Integer):
        return 1
    if isinstance(kind, Numeric):
        return Decimal("1")
    if isinstance(kind, DateTime):
        return datetime.now(timezone.utc) if kind.timezone else datetime(2026, 1, 1)
    if isinstance(kind, Date):
        return date(2026, 1, 1)
    if isinstance(kind, String):
        return uuid.uuid4().hex[: kind.length or 32]
    if isinstance(kind, LargeBinary):
        return b"x"
    if isinstance(kind, JSON):
        return {}
    python = getattr(kind, "python_type", None)
    return {} if python in (dict, None) else python()


def _row(table, **fixed):
    # A column the table gives a default is left out, so the default applies.
    # Filling it with a placeholder instead changes what the row means: a
    # workspace's status would stop being `active` (ADR 0052) and every job
    # that skips suspended workspaces would skip this one too.
    values = {
        c.name: _value(c) for c in table.columns
        if c.name not in fixed
        and (not c.nullable or c.primary_key)
        and (c.primary_key or (c.default is None and c.server_default is None))
    }
    return values | fixed


class Stack:
    def __init__(self, owner, app):
        self.owner, self.app, self.rows = owner, app, {}

    def bound(self, workspace_id):
        return row_security.scoped_maker(self.app, workspace_id)


@pytest_asyncio.fixture
async def stack(postgres_sessions, monkeypatch):
    monkeypatch.setattr(get_settings(), "row_security_enabled", True)
    base = make_url(os.environ["POSTGRES_TEST_URL"])
    options = postgres_sessions.kw["bind"].get_execution_options()
    schema = options["schema_translate_map"][None]
    role = f"app_{schema[-12:]}"
    path = {"server_settings": {"search_path": f"{schema},public"}}
    owner = create_async_engine(base, connect_args=path)
    app = create_async_engine(base.set(username=role, password="restricted"), connect_args=path)
    made = Stack(
        async_sessionmaker(owner, expire_on_commit=False), async_sessionmaker(app, expire_on_commit=False)
    )
    try:
        async with owner.begin() as conn:
            await conn.exec_driver_sql(f"CREATE ROLE {role} LOGIN PASSWORD 'restricted'")
            for _ in range(2):  # running it again changes nothing
                for statement in row_security.setup_statements(
                    TABLES, role, schema, conn.dialect.identifier_preparer.quote
                ):
                    await conn.exec_driver_sql(statement)
        yield made
    finally:
        await app.dispose()
        async with owner.begin() as conn:
            await conn.exec_driver_sql(f"DROP OWNED BY {role}")
            await conn.exec_driver_sql(f"DROP ROLE {role}")
        await owner.dispose()


@asynccontextmanager
async def _unchecked(stack):
    """Owner session that seeds rows without satisfying unrelated constraints."""
    async with stack.owner() as session, session.begin():
        await session.execute(text("SET LOCAL session_replication_role = replica"))
        yield session


async def _seed(stack):
    async with _unchecked(stack) as session:
        checks = (await session.execute(text(
            "SELECT conrelid::regclass::text, quote_ident(conname) FROM pg_constraint "
            "WHERE contype = 'c' AND connamespace = current_schema()::regnamespace"
        ))).all()
        for table, name in checks:
            await session.execute(text(f"ALTER TABLE {table} DROP CONSTRAINT {name}"))
    async with _unchecked(stack) as session:
        for workspace in (A, B):
            table = TABLES["workspaces"]
            await session.execute(insert(table).values(**_row(table, id=workspace)))
        order = [n for n in COVERED if n not in row_security.VIA_PARENT] + list(row_security.VIA_PARENT)
        for name in order:
            table = TABLES[name]
            for workspace in (A, B):
                if name in row_security.VIA_PARENT:
                    column, parent = row_security.VIA_PARENT[name]
                    row = _row(table, **{column: stack.rows[parent, workspace]["id"]})
                else:
                    row = _row(table, workspace_id=workspace)
                stack.rows[name, workspace] = row
                await session.execute(insert(table).values(**row))


def _is(table, row):
    return [c == row[c.name] for c in table.primary_key]


async def test_every_covered_table_is_isolated(stack):
    await _seed(stack)
    problems = []
    for name in COVERED:
        table = TABLES[name]
        mine, theirs = stack.rows[name, A], stack.rows[name, B]
        async with stack.app() as session:
            if await session.scalar(select(func.count()).select_from(table)):
                problems.append(f"{name}: readable without a workspace")
        async with stack.bound(A)() as session:
            count = select(func.count()).select_from(table)
            if await session.scalar(count) != 1 or await session.scalar(count.where(*_is(table, mine))) != 1:
                problems.append(f"{name}: reads more or less than its own row")
            touched = next(iter(table.primary_key))
            changed = await session.execute(
                table.update().where(*_is(table, theirs)).values({touched: theirs[touched.name]})
            )
            removed = await session.execute(table.delete().where(*_is(table, theirs)))
            if changed.rowcount or removed.rowcount:
                problems.append(f"{name}: writes another workspace's row")
            column = row_security.VIA_PARENT.get(name, ("workspace_id",))[0]
            # Pointing its own row, or a new one, at the other workspace is refused.
            for statement in (
                insert(table).values(**_row(table, **{column: theirs[column]})),
                table.update().where(*_is(table, mine)).values({column: theirs[column]}),
            ):
                try:
                    async with session.begin_nested():
                        await session.execute(statement)
                except DBAPIError as error:
                    if "row-level security" not in str(error):
                        problems.append(f"{name}: refused for another reason: {error.orig}")
                else:
                    problems.append(f"{name}: accepts a row of another workspace")
            await session.rollback()
    assert not problems, "\n".join(problems)


async def test_the_workspace_outlives_a_commit_and_does_not_leak_to_the_pool(stack):
    await _seed(stack)
    count = select(func.count()).select_from(Transaction)
    async with stack.app() as session:
        assert await session.scalar(count) == 0
        await row_security.bind_workspace(session, A)  # transaction already open
        assert await session.scalar(count) == 1
        await session.commit()
        assert await session.scalar(count) == 1
        await session.rollback()
        assert await session.scalar(count) == 1
        await row_security.bind_workspace(session, B)
        assert await session.scalar(select(Transaction.workspace_id)) == B
    async with stack.app() as session:  # same pooled connection
        assert await session.scalar(count) == 0


async def test_shared_expense_is_read_only_for_the_member(stack):
    await _seed(stack)
    member_user, other_user = uuid.uuid4(), uuid.uuid4()
    shared = stack.rows["transactions", B]["id"]
    async with _unchecked(stack) as session:
        group = _row(TABLES["groups"], workspace_id=B)
        member = _row(
            TABLES["group_members"], workspace_id=B, group_id=group["id"], linked_user_id=member_user
        )
        split = _row(
            TABLES["transaction_splits"], workspace_id=B, transaction_id=shared, group_member_id=member["id"]
        )
        for name, row in (("groups", group), ("group_members", member), ("transaction_splits", split)):
            await session.execute(insert(TABLES[name]).values(**row))
    table = TABLES["transactions"]
    for user, seen in ((member_user, 2), (other_user, 1), (None, 1)):
        async with stack.app() as session:
            await row_security.bind_workspace(session, A, user)
            assert await session.scalar(select(func.count()).select_from(table)) == seen
            assert (await session.execute(table.delete().where(table.c.id == shared))).rowcount == 0
            assert (await session.execute(
                table.update().where(table.c.id == shared).values(description="x")
            )).rowcount == 0


GROUP_TABLES = ("groups", "group_members", "group_settlements", "transaction_splits")


async def _group(stack, workspace, linked_user=None, recorded_from=None):
    """A group in `workspace` with one member, a settlement and a split.

    The settlement and the split are recorded from `recorded_from` (the group's
    own workspace by default), as a linked member does from their own one.
    """
    recorded_from = recorded_from or workspace
    group = _row(TABLES["groups"], workspace_id=workspace)
    member = _row(
        TABLES["group_members"], workspace_id=workspace, group_id=group["id"],
        linked_user_id=linked_user, is_self=False,
    )
    rows = {
        "groups": group,
        "group_members": member,
        "group_settlements": _row(
            TABLES["group_settlements"], workspace_id=recorded_from, group_id=group["id"],
            from_member_id=member["id"], to_member_id=member["id"],
        ),
        "transaction_splits": _row(
            TABLES["transaction_splits"], workspace_id=recorded_from,
            transaction_id=stack.rows["transactions", recorded_from]["id"], group_member_id=member["id"],
        ),
    }
    async with _unchecked(stack) as session:
        for name, row in rows.items():
            await session.execute(insert(TABLES[name]).values(**row))
    return rows


async def _seen(session, rows):
    found = {}
    for name in GROUP_TABLES:
        table = TABLES[name]
        found[name] = await session.scalar(
            select(func.count()).select_from(table).where(table.c.id == rows[name]["id"])
        )
    return found


async def test_a_group_of_another_workspace_stays_out(stack):
    """Issue #691: the group tables were outside the policies, so any session read them."""
    await _seed(stack)
    theirs = await _group(stack, B, linked_user=uuid.uuid4())
    nothing = dict.fromkeys(GROUP_TABLES, 0)
    async with stack.app() as session:
        assert await _seen(session, theirs) == nothing, "read without a workspace"
    for user in (None, uuid.uuid4()):
        async with stack.app() as session:
            await row_security.bind_workspace(session, A, user)
            assert await _seen(session, theirs) == nothing, "read from another workspace"
            for name in GROUP_TABLES:
                table = TABLES[name]
                row = theirs[name]
                assert (await session.execute(table.delete().where(table.c.id == row["id"]))).rowcount == 0
                assert (await session.execute(
                    table.update().where(table.c.id == row["id"]).values(id=row["id"])
                )).rowcount == 0
            await session.rollback()


async def test_a_member_reaches_the_group_from_their_own_workspace(stack):
    """What the group screens read across workspaces keeps working."""
    await _seed(stack)
    member_user = uuid.uuid4()
    theirs = await _group(stack, B, linked_user=member_user)
    async with stack.app() as session:
        await row_security.bind_workspace(session, A, member_user)
        assert await _seen(session, theirs) == dict.fromkeys(GROUP_TABLES, 1)
        # Reading the group is not owning it: its rows stay the owner's to change.
        for name in ("transaction_splits", "group_members", "groups"):
            table = TABLES[name]
            assert (await session.execute(table.delete().where(table.c.id == theirs[name]["id"]))).rowcount == 0
        # A settlement is recorded from the member's own workspace, into the group.
        settlements = TABLES["group_settlements"]
        await session.execute(insert(settlements).values(**_row(
            settlements, workspace_id=A, group_id=theirs["groups"]["id"],
            from_member_id=theirs["group_members"]["id"], to_member_id=theirs["group_members"]["id"],
        )))
        await session.rollback()
    # The group's own workspace sees what a linked member recorded from theirs,
    # and the owner may correct or remove that settlement.
    ours = await _group(stack, B, recorded_from=A)
    async with stack.bound(B)() as session:
        assert await _seen(session, ours) == dict.fromkeys(GROUP_TABLES, 1)
        settlements = TABLES["group_settlements"]
        changed = await session.execute(
            settlements.update().where(settlements.c.id == ours["group_settlements"]["id"]).values(notes="x")
        )
        assert changed.rowcount == 1
        await session.rollback()


async def test_a_shared_group_works_over_the_api_under_the_restricted_role(stack, monkeypatch):
    """Owner and linked member each from their own workspace, a stranger kept out."""
    async def sessions():
        async with stack.app() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_async_session, sessions)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        people = {}
        for name in ("owner", "friend", "stranger"):
            email, password = f"{name}@example.com", "Correct-horse-9"
            made = await client.post("/api/auth/register", json={"email": email, "password": password})
            assert made.status_code == 201, made.text
            login = await client.post("/api/auth/login", data={"username": email, "password": password})
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
            account = await client.post("/api/accounts", headers=headers, json={
                "name": f"{name} bank", "type": "checking", "balance": 0, "currency": "USD",
            })
            assert account.status_code == 201, account.text
            people[name] = (headers, account.json()["id"])
        owner, friend, stranger = (people[n][0] for n in ("owner", "friend", "stranger"))
        group = (await client.post("/api/groups", headers=owner, json={
            "name": "Trip", "kind": "social", "default_currency": "USD",
        })).json()
        base = f"/api/groups/{group['id']}"
        me = (await client.post(f"{base}/members", headers=owner, json={"name": "Me", "is_self": True})).json()
        pal = (await client.post(
            f"{base}/members", headers=owner, json={"name": "Friend", "email": "friend@example.com"}
        )).json()
        for who, account_id, amount in ((owner, people["owner"][1], 90), (friend, people["friend"][1], 30)):
            made = await client.post("/api/transactions", headers=who, json={
                "account_id": account_id, "description": "Dinner", "amount": amount,
                "date": "2026-04-28", "type": "debit", "currency": "USD",
                "splits": {"share_type": "equal", "splits": [
                    {"group_member_id": me["id"]}, {"group_member_id": pal["id"]},
                ]},
            })
            assert made.status_code == 201, made.text
        for who in (owner, friend):
            for path in ("", "/members", "/transactions", "/balances", "/summary", "/settlements"):
                assert (await client.get(f"{base}{path}", headers=who)).status_code == 200, path
            assert len((await client.get(f"{base}/transactions", headers=who)).json()) == 2
        shared = [t for t in (await client.get("/api/transactions", headers=friend)).json()["items"]
                  if t.get("is_shared")]
        assert len(shared) == 1
        settled = await client.post(f"{base}/settlements", headers=friend, json={
            "from_member_id": pal["id"], "to_member_id": me["id"], "amount": 30,
            "currency": "USD", "date": "2026-04-29",
        })
        assert settled.status_code == 201, settled.text
        corrected = await client.patch(
            f"{base}/settlements/{settled.json()['id']}", headers=owner, json={"notes": "cash"}
        )
        assert corrected.status_code == 200, corrected.text
        assert (await client.get(base, headers=stranger)).status_code == 404
        assert (await client.get("/api/groups", headers=stranger)).json() == []


async def test_the_quota_counts_connections_across_workspaces_and_reads_nothing_else(stack):
    """ADR 0049: bound to one workspace, the request still learns how many
    connections every workspace its user created holds, and only that number."""
    from app.services import quota_service

    await _seed(stack)
    user = uuid.uuid4()
    async with _unchecked(stack) as session:
        await session.execute(TABLES["workspaces"].update().values(created_by_user_id=user))
    connections = TABLES["bank_connections"]
    async with stack.bound(A)() as session:
        assert await session.scalar(select(func.count()).select_from(connections)) == 1
        assert await quota_service.count_bank_connections(session, user) == 2
        assert await quota_service.count_bank_connections(session, uuid.uuid4()) == 0
    async with _unchecked(stack) as session:
        await session.execute(TABLES["workspaces"].update().where(TABLES["workspaces"].c.id == B).values(is_archived=True))
    async with stack.bound(A)() as session:
        assert await quota_service.count_bank_connections(session, user) == 1
    async with stack.owner() as session:
        public = await session.scalar(text(
            "SELECT has_function_privilege('public', 'securo_owned_bank_connections(uuid)', 'EXECUTE')"
        ))
        assert public is False


async def test_a_provider_webhook_finds_its_connections_by_id_alone(stack):
    """Issue #2210: Pluggy's webhook knows only the item id. Unbound, the
    restricted role reads no connection, and the definer function answers with
    the ids the provider's id names, in any workspace, and nothing else."""
    from app.services import pluggy_webhook_service

    await _seed(stack)
    connections = TABLES["bank_connections"]
    mine, theirs = stack.rows["bank_connections", A]["id"], stack.rows["bank_connections", B]["id"]
    async with _unchecked(stack) as session:
        for row_id, item in ((mine, "item-a"), (theirs, "item-b")):
            await session.execute(
                connections.update().where(connections.c.id == row_id).values(provider="pluggy", external_id=item)
            )
    async with stack.app() as session:
        assert await session.scalar(select(func.count()).select_from(connections)) == 0
        assert await row_security.provider_connection_ids(session, "pluggy", "item-a") == [mine]
        assert await row_security.provider_connection_ids(session, "pluggy", "item-b") == [theirs]
        assert await row_security.provider_connection_ids(session, "enable_banking", "item-a") == []
        assert await row_security.provider_connection_ids(session, "pluggy", "item-unknown") == []
        # The webhook then binds each connection's own workspace to load it.
        found = await pluggy_webhook_service._connections(session, "item-b")
        assert [(c.id, c.workspace_id) for c in found] == [(theirs, B)]
    async with stack.bound(A)() as session:
        # Bound to one workspace, the ids of another's connection still come
        # back, and the rows stay hidden.
        assert await row_security.provider_connection_ids(session, "pluggy", "item-b") == [theirs]
        assert await session.scalar(select(func.count()).select_from(connections)) == 1
    async with stack.owner() as session:
        public = await session.scalar(text(
            "SELECT has_function_privilege('public', 'securo_provider_connections(text, text)', 'EXECUTE')"
        ))
        assert public is False


async def test_the_quota_counts_assistant_messages_across_workspaces_and_reads_nothing_else(stack):
    """ADR 0050: the monthly assistant count crosses workspaces the same way."""
    from app.services import quota_service

    await _seed(stack)
    user = uuid.uuid4()
    messages = TABLES["agent_messages"]
    async with _unchecked(stack) as session:
        await session.execute(TABLES["workspaces"].update().values(created_by_user_id=user))
        await session.execute(messages.update().values(
            role="user", instance_llm=True, created_at=datetime(2026, 11, 10, 12, tzinfo=timezone.utc),
        ))
    november, october = date(2026, 11, 15), date(2026, 10, 15)
    async with stack.bound(A)() as session:
        assert await session.scalar(select(func.count()).select_from(messages)) == 1
        assert await quota_service.count_assistant_messages(session, user, today=november) == 2
        assert await quota_service.count_assistant_messages(session, uuid.uuid4(), today=november) == 0
    # The function bounds the month too: B's message moves to October.
    async with _unchecked(stack) as session:
        await session.execute(messages.update().where(messages.c.id == stack.rows["agent_messages", B]["id"]).values(
            created_at=datetime(2026, 10, 31, 12, tzinfo=timezone.utc),
        ))
    async with stack.bound(A)() as session:
        assert await quota_service.count_assistant_messages(session, user, today=november) == 1
        assert await quota_service.count_assistant_messages(session, user, today=october) == 1
        assert await quota_service.count_assistant_messages(session, user, today=date(2026, 12, 15)) == 0
    async with stack.owner() as session:
        public = await session.scalar(text(
            "SELECT has_function_privilege('public', "
            "'securo_owned_assistant_messages(uuid, timestamptz, timestamptz)', 'EXECUTE')"
        ))
        assert public is False


async def test_the_operator_tells_an_account_above_its_numbers_in_each_workspace(stack, monkeypatch):
    """ADR 0055: the operator's request works for no workspace, yet the notice
    lands in every workspace the account created, and the session works for
    none again afterwards."""
    from app.models.notification import Notification
    from app.services import notification_service

    monkeypatch.setattr(get_settings(), "managed_instance", True)
    await _seed(stack)
    user = uuid.uuid4()
    async with _unchecked(stack) as session:
        await session.execute(insert(TABLES["users"]).values(**_row(TABLES["users"], id=user, is_active=True)))
        await session.execute(TABLES["workspaces"].update().values(created_by_user_id=user))
        await session.execute(insert(TABLES["user_quotas"]).values(
            **_row(TABLES["user_quotas"], user_id=user, max_bank_connections=1,
                   excess_effective_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
        ))
    async with stack.app() as session:
        await notification_service.quota_changed(session, user)
        assert row_security.bound_to(session) is None
        assert await session.scalar(select(func.count()).select_from(Transaction)) == 0
        await session.commit()
    async with stack.owner() as session:
        told = await session.scalars(
            select(Notification.workspace_id).where(Notification.kind == notification_service.QUOTA_EXCESS)
        )
        assert sorted(told.all()) == sorted([A, B])

    async with _unchecked(stack) as session:
        await session.execute(TABLES["user_quotas"].update().values(excess_effective_at=None))
    async with stack.app() as session:
        await notification_service.quota_changed(session, user)
        await session.commit()
    async with stack.owner() as session:
        open_notices = await session.scalar(
            select(func.count()).select_from(Notification).where(
                Notification.kind == notification_service.QUOTA_EXCESS, Notification.resolved_at.is_(None)
            )
        )
        assert open_notices == 0


async def test_jobs_run_one_workspace_at_a_time(stack):
    await _seed(stack)
    seen = []
    for maker in await row_security.workspace_makers(stack.app):
        async with maker() as session:
            seen += [(await session.scalars(select(Transaction.workspace_id))).all()]
    assert sorted(seen) == sorted([[A], [B]])
    for name in row_security.LOOKUP_TABLES:
        maker = await row_security.maker_for_row(stack.app, name, stack.rows[name, B]["id"])
        async with maker() as session:
            assert (await session.scalars(select(TABLES[name].c.workspace_id))).all() == [B]
    gone = await row_security.maker_for_row(stack.app, "agents", uuid.uuid4())
    async with gone() as session:
        assert await session.scalar(select(func.count()).select_from(Transaction)) == 0


async def test_startup_refuses_a_role_that_bypasses_the_policies(stack):
    async with stack.app() as session:
        await row_security.check_connection(session)
    async with stack.owner() as session:
        with pytest.raises(RuntimeError, match="bypasses row security"):
            await row_security.check_connection(session)
        await session.execute(text("ALTER TABLE transactions DISABLE ROW LEVEL SECURITY"))
        await session.commit()
    async with stack.app() as session:
        with pytest.raises(RuntimeError, match="not set up"):
            await row_security.check_connection(session)


async def test_off_changes_nothing(stack, monkeypatch):
    monkeypatch.setattr(get_settings(), "row_security_enabled", False)
    assert await row_security.workspace_makers(stack.app) == [stack.app]
    assert await row_security.maker_for_row(stack.app, "agents", uuid.uuid4()) is stack.app
    async with stack.app() as session:
        await row_security.bind_workspace(session, A)
        assert row_security.bound_to(session) is None


TASK_MODULES = sorted(
    path for folder in ("app/tasks", "app/agents/tasks")
    for path in (Path(__file__).parents[1] / folder).glob("*.py")
    if "create_async_engine" in path.read_text()
)


@pytest.mark.parametrize("path", TASK_MODULES, ids=lambda path: path.stem)
def test_every_job_module_takes_its_sessions_by_workspace(path):
    assert re.search(r"await (workspace_makers|maker_for_row)\(", path.read_text())


JOBS = [
    ("app.tasks.sync_tasks", "_make_session_maker", "_sync_all"),
    ("app.tasks.recurring_tasks", "_make_session_maker", "_generate_all"),
    ("app.tasks.asset_tasks", "_make_session_maker", "_apply_growth_rules"),
    ("app.tasks.asset_tasks", "_make_session_maker", "_refresh_market_prices"),
    ("app.tasks.fx_rate_tasks", "_make_session_maker", "_restamp_recurring_fx"),
    ("app.tasks.fx_rate_tasks", "_make_session_maker", "_restamp_fallback_transactions"),
    ("app.tasks.fx_backfill_tasks", "_make_session_maker", "_backfill_primary_amounts"),
    ("app.tasks.invoice_schedule_tasks", "_make_session_maker", "_generate_all"),
    ("app.tasks.plugin_tasks", "_session_maker", "_sync_due"),
    ("app.tasks.backup_tasks", "_make_session_maker", "_run_scheduled_backups"),
    ("app.tasks.notification_tasks", "_make_session_maker", "_evaluate_all"),
    ("app.tasks.notification_tasks", "_make_session_maker", "_deliver"),
]


async def _add_workspaces(stack):
    """Two workspaces with one owner each. Returns {workspace id: user id}."""
    owners = {A: uuid.uuid4(), B: uuid.uuid4()}
    async with _unchecked(stack) as session:
        for workspace, user in owners.items():
            await session.execute(insert(TABLES["users"]).values(**_row(
                TABLES["users"], id=user, email=f"{user}@example.com", preferences={"currency_display": "USD"}
            )))
            await session.execute(insert(TABLES["workspaces"]).values(**_row(
                TABLES["workspaces"], id=workspace, kind="personal", default_currency="USD"
            )))
    return owners


@pytest.mark.parametrize(("module", "maker", "job"), JOBS, ids=[f"{m}.{j}" for m, _, j in JOBS])
async def test_each_job_works_every_workspace_and_only_inside_one(stack, monkeypatch, module, maker, job):
    await _add_workspaces(stack)
    tasks = importlib.import_module(module)

    class Engine:
        async def dispose(self):
            pass

    monkeypatch.setattr(tasks, maker, lambda: (Engine(), stack.app))
    # A query on a covered table outside a workspace is the job skipping the boundary.
    covered = re.compile(r"\b(?:FROM|JOIN|UPDATE|INTO) \"?(%s)\"?\b" % "|".join(COVERED))
    entered, loose = set(), []

    def watch(state):
        bound = state.session.info.get(row_security._WORKSPACE)
        entered.add(bound)
        if bound is None and covered.search(str(state.statement)):
            loose.append(str(state.statement))

    event.listen(Session, "do_orm_execute", watch)
    try:
        await getattr(tasks, job)()
    finally:
        event.remove(Session, "do_orm_execute", watch)
    assert {A, B} <= entered
    assert not loose


async def test_recurring_job_creates_each_workspace_its_own_rows(stack, monkeypatch):
    from app.tasks import recurring_tasks

    owners = await _add_workspaces(stack)
    table, accounts = TABLES["recurring_transactions"], TABLES["accounts"]
    async with _unchecked(stack) as session:
        for workspace, user in owners.items():
            account = _row(accounts, workspace_id=workspace, user_id=user, type="checking", currency="USD")
            await session.execute(insert(accounts).values(**account))
            await session.execute(insert(table).values(**_row(
                table, workspace_id=workspace, user_id=user, account_id=account["id"], type="debit",
                currency="USD", frequency="monthly", weekend_adjustment="none", is_active=True, auto_generate=True, start_date=date(2026, 1, 1),
                next_occurrence=date(2026, 1, 1), end_date=date(2026, 1, 31),
            )))

    class Engine:
        async def dispose(self):
            pass

    monkeypatch.setattr(recurring_tasks, "_make_session_maker", lambda: (Engine(), stack.app))
    assert await recurring_tasks._generate_all() == 2
    async with stack.owner() as session:
        made = (await session.execute(select(Transaction.workspace_id, Transaction.user_id))).all()
    assert sorted(map(tuple, made)) == sorted(owners.items())


async def test_recurring_job_opens_one_session_per_workspace(stack, monkeypatch):
    """Only the people with a schedule in a workspace are asked to generate there,
    and each workspace gets one session, however many users the instance has."""
    from app.services import recurring_transaction_service
    from app.tasks import recurring_tasks

    owners = await _add_workspaces(stack)
    table, accounts = TABLES["recurring_transactions"], TABLES["accounts"]
    async with _unchecked(stack) as session:
        for n in range(30):
            user = uuid.uuid4()
            await session.execute(insert(TABLES["users"]).values(**_row(
                TABLES["users"], id=user, email=f"idle-{n}-{user}@example.com", preferences={}
            )))
        account = _row(accounts, workspace_id=A, user_id=owners[A], type="checking", currency="USD")
        await session.execute(insert(accounts).values(**account))
        await session.execute(insert(table).values(**_row(
            table, workspace_id=A, user_id=owners[A], account_id=account["id"], type="debit",
            currency="USD", frequency="monthly", weekend_adjustment="none", is_active=True,
            auto_generate=True, start_date=date(2026, 1, 1), next_occurrence=date(2026, 1, 1),
            end_date=date(2026, 1, 31),
        )))

    class Engine:
        async def dispose(self):
            pass

    opened: list = []
    asked: list = []
    real_makers = recurring_tasks.workspace_makers
    real_generate = recurring_transaction_service.generate_pending

    async def counting_makers(session_maker):
        def counted(maker):
            def open_session():
                opened.append(maker)
                return maker()
            return open_session
        return [counted(maker) for maker in await real_makers(session_maker)]

    async def counting_generate(session, user_id, **kwargs):
        asked.append((row_security.bound_to(session), user_id))
        return await real_generate(session, user_id, **kwargs)

    monkeypatch.setattr(recurring_tasks, "_make_session_maker", lambda: (Engine(), stack.app))
    monkeypatch.setattr(recurring_tasks, "workspace_makers", counting_makers)
    monkeypatch.setattr(recurring_transaction_service, "generate_pending", counting_generate)
    assert await recurring_tasks._generate_all() == 1
    async with stack.owner() as session:
        workspaces = await session.scalar(select(func.count()).select_from(TABLES["workspaces"]))
        users = await session.scalar(select(func.count()).select_from(TABLES["users"]))
    assert users >= 32
    # Before, one session per workspace and user: workspaces x users.
    assert len(opened) == workspaces
    assert asked == [(A, owners[A])]


async def _add_fx_rows(stack, owners):
    """30 users with nothing in any workspace, and in workspace A one row of each
    kind in the owner's dollars and one in reais. Returns the reais rows' ids."""
    recurring, accounts, transactions = (
        TABLES["recurring_transactions"], TABLES["accounts"], TABLES["transactions"]
    )
    async with _unchecked(stack) as session:
        for n in range(30):
            user = uuid.uuid4()
            await session.execute(insert(TABLES["users"]).values(**_row(
                TABLES["users"], id=user, email=f"idle-{n}-{user}@example.com", preferences={}
            )))
        await session.execute(insert(TABLES["fx_rates"]).values(**_row(
            TABLES["fx_rates"], base_currency="USD", quote_currency="BRL", date=date(2026, 1, 1),
            rate=Decimal("5"), source="test",
        )))
        account = _row(accounts, workspace_id=A, user_id=owners[A], type="checking", currency="BRL")
        await session.execute(insert(accounts).values(**account))
        made = {}
        for currency in ("USD", "BRL"):
            schedule = _row(
                recurring, workspace_id=A, user_id=owners[A], account_id=account["id"], type="debit",
                amount=Decimal("100"), currency=currency, frequency="monthly",
                weekend_adjustment="none", is_active=True, start_date=date(2026, 1, 1),
                next_occurrence=date(2026, 1, 1),
            )
            row = _row(
                transactions, workspace_id=A, user_id=owners[A], account_id=account["id"],
                type="debit", amount=Decimal("100"), currency=currency, date=date(2026, 1, 1),
                amount_primary=Decimal("100") if currency == "USD" else None,
                fx_rate_used=Decimal("1") if currency == "USD" else None,
            )
            await session.execute(insert(recurring).values(**schedule))
            await session.execute(insert(transactions).values(**row))
            made[currency] = (schedule["id"], row["id"])
    return made["BRL"]


async def test_fx_restamp_jobs_read_only_the_rows_to_convert(stack, monkeypatch):
    """Each workspace takes one query per job, which brings the rows in another
    currency than their owner's and those owners: not every user of the instance
    per workspace, nor the rows already in their owner's currency."""
    from app.models.recurring_transaction import RecurringTransaction
    from app.models.user import User
    from app.tasks import fx_rate_tasks

    owners = await _add_workspaces(stack)
    schedule_id, transaction_id = await _add_fx_rows(stack, owners)

    class Engine:
        async def dispose(self):
            pass

    monkeypatch.setattr(fx_rate_tasks, "_make_session_maker", lambda: (Engine(), stack.app))
    selects: dict = {}
    loaded: list = []

    def watch(state):
        if state.is_select:
            bound = state.session.info.get(row_security._WORKSPACE)
            selects[bound] = selects.get(bound, 0) + 1

    def on_load(target, _context):
        loaded.append((type(target).__name__, target.id))

    listeners = [
        (Session, "do_orm_execute", watch),
        (User, "load", on_load),
        (RecurringTransaction, "load", on_load),
        (Transaction, "load", on_load),
    ]
    for target, name, fn in listeners:
        event.listen(target, name, fn)
    try:
        assert await fx_rate_tasks._restamp_recurring_fx() == 1
        recurring_selects, selects = selects, {}
        recurring_loaded, loaded[:] = list(loaded), []
        assert await fx_rate_tasks._restamp_fallback_transactions() == 1
    finally:
        for target, name, fn in listeners:
            event.remove(target, name, fn)

    async with stack.owner() as session:
        users = await session.scalar(select(func.count()).select_from(TABLES["users"]))
        schedule = (await session.execute(
            select(TABLES["recurring_transactions"]).where(TABLES["recurring_transactions"].c.id == schedule_id)
        )).one()
        row = (await session.execute(
            select(TABLES["transactions"]).where(TABLES["transactions"].c.id == transaction_id)
        )).one()
    assert users >= 32
    assert schedule.amount_primary == Decimal("20.00")
    assert row.amount_primary == Decimal("20.00")
    # Before: one more query for every user of the instance in each workspace.
    assert recurring_selects[B] == 2  # the timezone and the row query
    assert recurring_selects[A] <= 5  # the same, and the rate lookups of one row
    assert sorted(recurring_loaded) == sorted([("RecurringTransaction", schedule_id), ("User", owners[A])])
    # Before: every user, and the owner's dollar row at 1:1, loaded in each workspace.
    assert selects[B] == 2
    assert sorted(loaded) == sorted([("Transaction", transaction_id), ("User", owners[A])])


async def test_a_bill_whose_account_moved_away_writes_nothing(stack, monkeypatch):
    """The policy hides the moved account, so the job must not read None as fine."""
    from app.tasks import recurring_tasks

    owners = await _add_workspaces(stack)
    table, accounts = TABLES["recurring_transactions"], TABLES["accounts"]
    async with _unchecked(stack) as session:
        account = _row(accounts, workspace_id=B, user_id=owners[B], type="checking", currency="USD")
        await session.execute(insert(accounts).values(**account))
        bill = _row(
            table, workspace_id=A, user_id=owners[A], account_id=account["id"], type="debit",
            currency="USD", frequency="monthly", weekend_adjustment="none", is_active=True,
            auto_generate=True, start_date=date(2026, 1, 1), next_occurrence=date(2026, 1, 1),
            end_date=date(2026, 1, 31),
        )
        await session.execute(insert(table).values(**bill))

    class Engine:
        async def dispose(self):
            pass

    monkeypatch.setattr(recurring_tasks, "_make_session_maker", lambda: (Engine(), stack.app))
    assert await recurring_tasks._generate_all() == 0
    async with stack.owner() as session:
        assert await session.scalar(select(func.count()).select_from(Transaction)) == 0
        pointer = await session.scalar(select(table.c.next_occurrence).where(table.c.id == bill["id"]))
    assert pointer == date(2026, 1, 1)


async def test_an_access_token_sees_nothing_shared(stack):
    """A token's request is bound without its creator, so the shared policy gives it nothing."""
    from types import SimpleNamespace

    from starlette.requests import Request

    from app.core.workspace_context import current_workspace
    from app.models.user import User

    owners = await _add_workspaces(stack)
    person = owners[A]
    transactions = TABLES["transactions"]
    async with _unchecked(stack) as session:
        await session.execute(insert(TABLES["workspace_members"]).values(**_row(
            TABLES["workspace_members"], workspace_id=A, user_id=person, role="owner"
        )))
        for workspace in (A, B):
            await session.execute(insert(transactions).values(**_row(transactions, workspace_id=workspace)))
        shared = await session.scalar(select(transactions.c.id).where(transactions.c.workspace_id == B))
        group = _row(TABLES["groups"], workspace_id=B)
        member = _row(TABLES["group_members"], workspace_id=B, group_id=group["id"], linked_user_id=person)
        split = _row(
            TABLES["transaction_splits"], workspace_id=B, transaction_id=shared, group_member_id=member["id"]
        )
        for name, row in (("groups", group), ("group_members", member), ("transaction_splits", split)):
            await session.execute(insert(TABLES[name]).values(**row))
    for token, seen in ((None, 2), (SimpleNamespace(workspace_id=A), 1)):
        async with stack.app() as session:
            user = await session.get(User, person)
            assert user is not None
            request = Request({"type": "http", "headers": [], "state": {"access_token": token}})
            # Driven the way FastAPI drives a yield dependency: up to the yield, then on to its end.
            dependency = current_workspace(request, None, user, session)
            assert (await anext(dependency)).id == A
            assert await session.scalar(select(func.count()).select_from(transactions)) == seen
            assert await anext(dependency, None) is None


async def test_the_api_works_under_the_restricted_role(stack, monkeypatch):
    """Sign up, then read and write over HTTP, with a second person kept out."""
    async def sessions():
        async with stack.app() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_async_session, sessions)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        people = []
        for name in ("one", "two"):
            email, password = f"{name}@example.com", "Correct-horse-9"
            made = await client.post("/api/auth/register", json={"email": email, "password": password})
            assert made.status_code == 201, made.text
            login = await client.post("/api/auth/login", data={"username": email, "password": password})
            assert login.status_code == 200, login.text
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
            account = await client.post(
                "/api/accounts", headers=headers,
                json={"name": f"{name} bank", "type": "checking", "balance": 10, "currency": "USD"},
            )
            assert account.status_code == 201, account.text
            tx = await client.post("/api/transactions", headers=headers, json={
                "account_id": account.json()["id"], "description": f"{name} lunch", "amount": 5,
                "date": "2026-01-05", "type": "debit", "currency": "USD",
            })
            assert tx.status_code == 201, tx.text
            people.append((name, headers, account.json()["id"], tx.json()["id"]))
        for (name, headers, *_), (_, _, account_id, tx_id) in (people, people[::-1]):
            listed = (await client.get("/api/accounts", headers=headers)).json()
            assert f"{name} bank" in {a["name"] for a in listed}
            assert account_id not in {a["id"] for a in listed}
            assert (await client.get("/api/categories", headers=headers)).json()
            assert (await client.get(f"/api/accounts/{account_id}", headers=headers)).status_code == 404
            patched = await client.patch(f"/api/transactions/{tx_id}", headers=headers, json={"description": "x"})
            assert patched.status_code == 404
            for path in ("/api/transactions", "/api/dashboard/summary", "/api/budgets", "/api/payees"):
                assert (await client.get(path, headers=headers)).status_code == 200, path
