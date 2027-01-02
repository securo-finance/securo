import os
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock, patch

# --- Agents test setup (must run BEFORE app.main is imported) ---------------
# Force the optional agents feature on for the test process so the routes
# are mounted and the agent models are reachable. Provide deterministic
# JWT/MCP secrets so test fixtures can mint tokens.
os.environ.setdefault("AGENTS_ENABLED", "true")
os.environ.setdefault("AGENTS_MCP_JWT_SECRET", "test-secret-not-for-production-32-bytes")
os.environ.setdefault("AGENTS_BUILTIN_MCP_URL", "http://test-mcp:8765/mcp")
# Tests use synthetic credentials, never local deployment secrets. Explicit
# Settings(_secrets_dir=...) tests still exercise secret-file loading.
os.environ["SECRET_KEY"] = "synthetic-test-signing-key-not-for-production"
# Pluggy's webhook is mounted only with a signing secret (ADR 0004): the test
# process sets one so the route is covered by the write-gate and contract
# sweeps. tests/test_pluggy_webhook.py checks the app without it.
os.environ.setdefault("PLUGGY_WEBHOOK_SECRET", "whsec_" + "0" * 64)
os.environ["CREDENTIALS_DIRECTORY"] = ""
# Fiscal documents are mounted only when turned on, too;
# tests/test_fiscal_issuers.py checks the app without them.
os.environ["FISCAL_DOCUMENTS_ENABLED"] = "true"

# pgvector's Vector type only compiles on PostgreSQL. Tests use SQLite, so
# we shim it with JSON before any model module imports it. Production runs
# pgvector unchanged.
import sqlalchemy.types  # noqa: E402
import pgvector.sqlalchemy as _pgv  # noqa: E402


class _VectorJSON(sqlalchemy.types.JSON):
    """JSON-backed stand-in for pgvector's Vector type, for SQLite tests."""

    cache_ok = True

    def __init__(self, dim=None, *args, **kwargs):
        super().__init__(*args, **kwargs)

    def cosine_distance(self, other):  # type: ignore[override]
        # Tests for similarity_search are exercised against the real Postgres;
        # the SQLite path just needs a valid SQL fragment.
        from sqlalchemy import literal
        return literal(0.5)


setattr(_pgv, "Vector", _VectorJSON)
# ---------------------------------------------------------------------------

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import event, text  # noqa: E402
from sqlalchemy.dialects.postgresql import UUID  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker  # noqa: E402

from app.core.database import Base, get_async_session  # noqa: E402
from app.main import app  # noqa: E402
from fastapi_users_db_sqlalchemy.generics import GUID  # noqa: E402
from app.models.user import User  # noqa: E402
from app.models.passkey import UserPasskey  # noqa: E402,F401
from app.models.category import Category  # noqa: E402
from app.models.bank_connection import BankConnection  # noqa: E402
from app.models.account import Account  # noqa: E402
from app.models.account_card import AccountCard  # noqa: E402,F401
from app.models.transaction import Transaction  # noqa: E402
from app.models.rule import Rule  # noqa: E402
from app.models.asset import Asset  # noqa: E402,F401
from app.models.asset_value import AssetValue  # noqa: E402,F401
from app.models.transaction_attachment import TransactionAttachment  # noqa: E402,F401
from app.models.payee import Payee, PayeeMapping  # noqa: E402,F401
from app.models.app_settings import AppSetting  # noqa: E402,F401
from app.models.goal import Goal  # noqa: E402,F401
from app.models.credit_card_bill import CreditCardBill  # noqa: E402,F401
from app.models.group import Group, GroupMember  # noqa: E402,F401
from app.models.transaction_split import TransactionSplit  # noqa: E402,F401
from app.models.group_settlement import GroupSettlement  # noqa: E402,F401
from app.models.workspace import Workspace, WorkspaceMember  # noqa: E402,F401
# Agent models — gated by AGENTS_ENABLED above so tests always cover them.
from app.agents.models import (  # noqa: E402,F401
    Agent,
    AgentTool,
    Conversation,
    Message,
    KnowledgeDoc,
    KnowledgeChunk,
    LlmUsage,
)

# In-memory SQLite keeps tests independent of external databases and other
# workers. StaticPool shares the connection across fixtures and tests on the
# session-scoped event loop so they see the same schema state.
from sqlalchemy.pool import StaticPool  # noqa: E402
from tests.pg_teardown import run_teardown  # noqa: E402

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"

engine = create_async_engine(
    TEST_DATABASE_URL,
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


# The income/expenses report buckets its periods with PostgreSQL's `to_char`
# (and `extract` for weekly). SQLite has neither, so register a minimal
# emulation of the formats the report uses (daily, monthly, yearly) on the
# test engine. Weekly is left out: SQLite cannot compile `extract('isoyear')`,
# and its label helper is covered by the pure-function tests.
def sqlite_to_char(value, fmt):
    if value is None:
        return None
    year, month, day = str(value)[:10].split("-")
    if fmt == "YYYY-MM-DD":
        return f"{year}-{month}-{day}"
    if fmt == "YYYY-MM":
        return f"{year}-{month}"
    if fmt == "YYYY":
        return year
    return str(value)[:10]


@event.listens_for(engine.sync_engine, "connect")
def _register_sqlite_to_char(dbapi_connection, _connection_record):
    dbapi_connection.create_function("to_char", 2, sqlite_to_char)


# SQLite gives the PostgreSQL UUID type numeric affinity, corrupting UUID hex
# that looks like a number. Keep its normal bind/result handling but store text;
# the dialect-specific hook leaves PostgreSQL's native UUID DDL unchanged.
@compiles(UUID, "sqlite")
def _compile_sqlite_uuid(type_, compiler, **kw):
    return "CHAR(32)"


# `users.id` is fastapi-users' GUID, which SQLite stores dashed while the
# columns that point at it store hex, so `users.id = transactions.user_id`
# never matched here although it does on PostgreSQL (both are `uuid` there).
# Store it as hex too; reading it back accepts either form.
_guid_bind = GUID.process_bind_param


def _guid_bind_hex(self, value, dialect):
    if value is None or dialect.name == "postgresql":
        return _guid_bind(self, value, dialect)
    return (value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))).hex


GUID.process_bind_param = _guid_bind_hex


@pytest_asyncio.fixture(scope="session", loop_scope="session", autouse=True)
async def setup_database():
    """Create all tables once for the test session."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest_asyncio.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    """Provide a transactional test session that rolls back after each test."""
    async with TestSessionLocal() as session:
        yield session
        # Roll back any uncommitted changes
        await session.rollback()


@pytest_asyncio.fixture
async def postgres_sessions():
    """Give each PostgreSQL test its own schema, including under xdist."""
    url = os.environ.get("POSTGRES_TEST_URL")
    if not url:
        if os.environ.get("CI"):
            pytest.fail("CI must supply POSTGRES_TEST_URL for PostgreSQL tests")
        pytest.skip("isolated PostgreSQL not configured")
    schema = f"postgres_test_{uuid.uuid4().hex}"
    pg_engine = create_async_engine(url)
    scoped = pg_engine.execution_options(schema_translate_map={None: schema})
    try:
        async with pg_engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with scoped.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(scoped, expire_on_commit=False)
    finally:
        try:
            await run_teardown(pg_engine, f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await pg_engine.dispose()


@pytest_asyncio.fixture
async def clean_db(session: AsyncSession):
    """Clean all data between tests."""
    import aiosqlite

    assert not (session.new or session.dirty or session.deleted), (
        "clean_db requires a fresh session without pending ORM changes"
    )
    # Batch the same deletes into one driver round trip. An explicit BEGIN keeps
    # cleanup atomic: executescript otherwise runs each delete in autocommit.
    statements = ";\n".join(
        str(table.delete().compile(dialect=engine.dialect))
        for table in reversed(Base.metadata.sorted_tables)
    )
    connection = await session.connection()
    raw = await connection.get_raw_connection()
    driver = raw.driver_connection
    assert isinstance(driver, aiosqlite.Connection)
    # executescript implicitly commits an existing SQLite transaction. Fail
    # before touching data if a caller violates this fixture's fresh-session contract.
    assert not driver.in_transaction, "clean_db requires a fresh session without a transaction"
    async with driver.executescript("BEGIN;\n" + statements):
        pass
    await session.commit()


@pytest.fixture(scope="session", autouse=True)
def _fast_password_hashes():
    """Exercise real password hashing, verification and upgrades at test-only costs."""
    import bcrypt
    from pwdlib.hashers.argon2 import Argon2Hasher

    gensalt = bcrypt.gensalt

    def _test_gensalt(*args, **kwargs):
        if args or kwargs:
            return gensalt(*args, **kwargs)
        return gensalt(rounds=4)

    def _test_argon2_hasher(*args, **kwargs):
        # Explicit constructor calls retain all production parameter defaults.
        if args or kwargs:
            return Argon2Hasher(*args, **kwargs)
        return Argon2Hasher(time_cost=1, memory_cost=8, parallelism=1)

    with patch("bcrypt.gensalt", _test_gensalt), \
         patch("fastapi_users.password.Argon2Hasher", _test_argon2_hasher):
        yield


async def override_get_async_session() -> AsyncGenerator[AsyncSession, None]:
    from app.core.app_clock import use_timezone

    async with TestSessionLocal() as session:
        async with use_timezone(session):
            yield session


# Override the dependency
app.dependency_overrides[get_async_session] = override_get_async_session


@pytest_asyncio.fixture
async def client() -> AsyncGenerator[AsyncClient, None]:
    """Provide an async test client."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest.fixture
def oidc_only_settings():
    """Enable a complete OIDC-only policy and restore only changed keys."""
    from app.core.config import get_settings

    settings = get_settings()
    previous = {
        "oidc_enabled": settings.oidc_enabled,
        "oidc_discovery_url": settings.oidc_discovery_url,
        "oidc_client_id": settings.oidc_client_id,
        "local_auth_enabled": settings.local_auth_enabled,
    }
    settings.oidc_enabled = True
    settings.oidc_discovery_url = "https://id.example.com/.well-known/openid-configuration"
    settings.oidc_client_id = "securo"
    settings.local_auth_enabled = False
    yield settings
    for key, value in previous.items():
        setattr(settings, key, value)


@pytest_asyncio.fixture
async def test_user(session: AsyncSession, clean_db) -> User:
    """Create a test user with an auto-created Personal workspace.

    Pre-creates the workspace so the auto-stamp listener (registered on
    the financial models) can resolve `workspace_id` from `user_id` for
    legacy test fixtures that construct rows without setting it.
    """
    import bcrypt as _bcrypt

    hashed = _bcrypt.hashpw(b"testpass123", _bcrypt.gensalt()).decode()
    user = User(
        id=uuid.uuid4(),
        email="test@example.com",
        hashed_password=hashed,
        is_active=True,
        is_superuser=False,
        is_verified=True,
        preferences={
            "language": "pt-BR",
            "date_format": "DD/MM/YYYY",
            "timezone": "America/Sao_Paulo",
            "currency_display": "BRL",
        },
    )
    session.add(user)
    await session.flush()

    workspace = Workspace(
        id=uuid.uuid4(),
        name="Pessoal",
        kind="personal",
        created_by_user_id=user.id,
        default_currency="BRL",
        locale="pt-BR",
    )
    session.add(workspace)
    await session.flush()
    session.add(
        WorkspaceMember(
            id=uuid.uuid4(),
            workspace_id=workspace.id,
            user_id=user.id,
            role="owner",
        )
    )
    await session.commit()
    await session.refresh(user)
    return user


@pytest_asyncio.fixture
async def test_workspace(session: AsyncSession, test_user: User) -> Workspace:
    """Return the test user's default workspace (created by `test_user`)."""
    from sqlalchemy import select as _select
    result = await session.execute(
        _select(Workspace)
        .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
        .where(WorkspaceMember.user_id == test_user.id)
        .limit(1)
    )
    ws = result.scalar_one()
    return ws


@pytest_asyncio.fixture
async def auth_token(client: AsyncClient, test_user: User) -> str:
    """Get an auth token for the test user."""
    response = await client.post(
        "/api/auth/login",
        data={"username": "test@example.com", "password": "testpass123"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 200, f"Login failed: {response.text}"
    return response.json()["access_token"]


@pytest_asyncio.fixture
async def auth_headers(auth_token: str) -> dict:
    """Auth headers for authenticated requests."""
    return {"Authorization": f"Bearer {auth_token}"}


@pytest_asyncio.fixture
async def test_superuser(session: AsyncSession, clean_db) -> User:
    """Create a test superuser (admin)."""
    import bcrypt as _bcrypt

    hashed = _bcrypt.hashpw(b"adminpass123", _bcrypt.gensalt()).decode()
    user = User(
        id=uuid.uuid4(),
        email="admin@example.com",
        hashed_password=hashed,
        is_active=True,
        is_superuser=True,
        is_verified=True,
        preferences={
            "language": "en",
            "date_format": "MM/DD/YYYY",
            "timezone": "UTC",
            "currency_display": "USD",
        },
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


@pytest_asyncio.fixture
async def admin_auth_token(client: AsyncClient, test_superuser: User) -> str:
    """Get an auth token for the superuser."""
    response = await client.post(
        "/api/auth/login",
        data={"username": "admin@example.com", "password": "adminpass123"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 200, f"Admin login failed: {response.text}"
    return response.json()["access_token"]


@pytest_asyncio.fixture
async def admin_auth_headers(admin_auth_token: str) -> dict:
    """Auth headers for admin requests."""
    return {"Authorization": f"Bearer {admin_auth_token}"}


@pytest_asyncio.fixture
async def viewer_auth_headers(
    session: AsyncSession, client: AsyncClient, test_workspace: Workspace
) -> dict:
    """A second user who is a `viewer` member of the test workspace.

    Read-only by role. Exists so the write gate can be exercised over HTTP:
    the enforcement is a dependency wrapper, so asserting it at the service
    layer alone leaves the wiring between route and role untested — which is
    exactly the gap that let an audit conclude the gate was missing when it
    was not.
    """
    import bcrypt as _bcrypt

    user = User(
        id=uuid.uuid4(),
        email="viewer-role@example.com",
        hashed_password=_bcrypt.hashpw(b"viewerpass123", _bcrypt.gensalt()).decode(),
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add(user)
    await session.flush()
    session.add(
        WorkspaceMember(
            id=uuid.uuid4(),
            workspace_id=test_workspace.id,
            user_id=user.id,
            role="viewer",
        )
    )
    await session.commit()

    response = await client.post(
        "/api/auth/login",
        data={"username": "viewer-role@example.com", "password": "viewerpass123"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 200, f"Viewer login failed: {response.text}"
    return {
        "Authorization": f"Bearer {response.json()['access_token']}",
        # Explicit, because the viewer's *default* workspace resolution would
        # otherwise decide which workspace this request lands in.
        "X-Workspace-Id": str(test_workspace.id),
    }


@pytest_asyncio.fixture
async def test_categories(session: AsyncSession, test_user: User) -> list[Category]:
    """Create test categories."""
    categories = []
    for name, icon, color in [
        ("Alimentação", "🍔", "#F59E0B"),
        ("Transporte", "🚗", "#3B82F6"),
        ("Receita", "💼", "#22C55E"),
    ]:
        cat = Category(
            id=uuid.uuid4(),
            user_id=test_user.id,
            name=name,
            icon=icon,
            color=color,
            is_system=True,
            is_income=name == "Receita",
        )
        session.add(cat)
        categories.append(cat)
    await session.commit()
    for cat in categories:
        await session.refresh(cat)
    return categories


@pytest_asyncio.fixture
async def test_connection(session: AsyncSession, test_user: User) -> BankConnection:
    """Create a test bank connection."""
    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        provider="test",
        external_id="ext-123",
        institution_name="Banco Teste",
        credentials={"token": "fake"},
        status="active",
        last_sync_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()
    await session.refresh(conn)
    return conn


@pytest_asyncio.fixture
async def test_account(session: AsyncSession, test_user: User, test_connection: BankConnection) -> Account:
    """Create a test account."""
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        connection_id=test_connection.id,
        external_id="acc-ext-123",
        name="Conta Corrente",
        type="checking",
        balance=Decimal("1500.00"),
        currency="BRL",
    )
    session.add(account)
    await session.commit()
    await session.refresh(account)
    return account


@pytest_asyncio.fixture
async def test_transactions(
    session: AsyncSession, test_user: User, test_account: Account, test_categories: list[Category]
) -> list[Transaction]:
    """Create test transactions in the current month so tests don't break as time passes."""
    today = date.today()
    transactions = []
    data = [
        ("UBER TRIP", Decimal("25.50"), today.replace(day=min(3, today.day)), "debit", test_categories[1].id),
        ("IFOOD RESTAURANTE", Decimal("45.00"), today.replace(day=min(4, today.day)), "debit", test_categories[0].id),
        ("SALARIO FEV", Decimal("8000.00"), today.replace(day=min(2, today.day)), "credit", test_categories[2].id),
        ("PIX RECEBIDO", Decimal("150.00"), today.replace(day=min(5, today.day)), "credit", None),
        ("NETFLIX", Decimal("39.90"), today.replace(day=1), "debit", None),
    ]
    for desc, amount, dt, typ, cat_id in data:
        txn = Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            account_id=test_account.id,
            category_id=cat_id,
            description=desc,
            amount=amount,
            date=dt,
            type=typ,
            source="manual",
            currency=test_account.currency,
            created_at=datetime.now(timezone.utc),
        )
        session.add(txn)
        transactions.append(txn)
    await session.commit()
    for txn in transactions:
        await session.refresh(txn)
    return transactions


@pytest_asyncio.fixture
async def test_rules(
    session: AsyncSession, test_user: User, test_categories: list[Category]
) -> list[Rule]:
    """Create test categorization rules using the new Rule model."""
    rules = []
    rule_data = [
        (
            "UBER rule",
            "or",
            [{"field": "description", "op": "starts_with", "value": "UBER"}],
            [{"op": "set_category", "value": str(test_categories[1].id)}],
            10,
        ),
        (
            "IFOOD rule",
            "or",
            [{"field": "description", "op": "starts_with", "value": "IFOOD"}],
            [{"op": "set_category", "value": str(test_categories[0].id)}],
            10,
        ),
        (
            "SALARIO rule",
            "and",
            [{"field": "description", "op": "contains", "value": "SALARIO"}],
            [{"op": "set_category", "value": str(test_categories[2].id)}],
            10,
        ),
    ]
    for name, conditions_op, conditions, actions, priority in rule_data:
        rule = Rule(
            id=uuid.uuid4(),
            user_id=test_user.id,
            name=name,
            conditions_op=conditions_op,
            conditions=conditions,
            actions=actions,
            priority=priority,
            is_active=True,
        )
        session.add(rule)
        rules.append(rule)
    await session.commit()
    for rule in rules:
        await session.refresh(rule)
    return rules


@pytest_asyncio.fixture
async def test_agent(session: AsyncSession, test_user: User) -> Agent:
    """A baseline agent for tests."""
    agent = Agent(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Test Agent",
        description="A test agent",
        system_prompt="You are a helpful assistant.",
        provider="openai",
        model="gpt-4o-mini",
        temperature=0.4,
    )
    session.add(agent)
    await session.commit()
    await session.refresh(agent)
    return agent


@pytest_asyncio.fixture
async def test_conversation(session: AsyncSession, test_user: User, test_agent: Agent) -> Conversation:
    conv = Conversation(
        id=uuid.uuid4(),
        user_id=test_user.id,
        agent_id=test_agent.id,
        channel="web",
    )
    session.add(conv)
    await session.commit()
    await session.refresh(conv)
    return conv


@pytest_asyncio.fixture
async def test_user_with_2fa(session: AsyncSession, clean_db) -> User:
    """Create a test user with 2FA enabled."""
    import bcrypt as _bcrypt
    import pyotp

    hashed = _bcrypt.hashpw(b"testpass123", _bcrypt.gensalt()).decode()
    totp_secret = pyotp.random_base32()
    user = User(
        id=uuid.uuid4(),
        email="2fa@example.com",
        hashed_password=hashed,
        is_active=True,
        is_superuser=False,
        is_verified=True,
        totp_secret=totp_secret,
        is_2fa_enabled=True,
        preferences={
            "language": "en",
            "date_format": "MM/DD/YYYY",
            "timezone": "UTC",
            "currency_display": "USD",
        },
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


@pytest.fixture(autouse=True)
def _fresh_timezone_cache():
    """One test's saved timezone must never leak into the next through the cache."""
    from app.core.app_clock import invalidate_timezone_cache

    invalidate_timezone_cache()
    yield
    invalidate_timezone_cache()


class _InMemoryRedis:
    """The few Redis commands the app uses beyond rate limiting, in memory."""

    def __init__(self):
        self.kv: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.sets: dict[str, set[str]] = {}
        self._seq = 0

    async def get(self, key):
        return self.kv.get(key)

    async def set(self, key, value, ex=None, nx=False, **_):
        if nx and key in self.kv:
            return None
        self.kv[key] = str(value)
        return True

    async def delete(self, *keys):
        n = 0
        for key in keys:
            # Like Redis, DEL removes a key of any type.
            found = [store.pop(key, None) is not None for store in (self.kv, self.hashes, self.streams, self.sets)]
            n += int(any(found))
        return n

    async def eval(self, script, numkeys, *args):
        # The two compare-and-set scripts of app.agents.runtime.runs, done
        # in one step as Redis runs a script.
        keys, argv = args[:numkeys], args[numkeys:]
        if self.kv.get(keys[0]) != str(argv[0]):
            return 0
        if "'SET'" not in script:
            self.kv.pop(keys[0])
            return 1
        holder = self.hashes.get(keys[1], {})
        now, stale_after = float(argv[3]), float(argv[4])
        if holder.get("status") == "running" and now - float(holder.get("heartbeat") or 0) <= stale_after:
            return 0  # the holder is alive after all
        self.kv[keys[0]] = str(argv[1])
        return 1

    async def hset(self, key, field=None, value=None, mapping=None):
        h = self.hashes.setdefault(key, {})
        if mapping:
            h.update({k: str(v) for k, v in mapping.items()})
        if field is not None:
            h[field] = str(value)
        return 1

    async def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    async def sadd(self, key, *members):
        bucket = self.sets.setdefault(key, set())
        before = len(bucket)
        bucket.update(str(m) for m in members)
        return len(bucket) - before

    async def srem(self, key, *members):
        bucket = self.sets.get(key, set())
        n = sum(1 for m in members if str(m) in bucket)
        bucket.difference_update(str(m) for m in members)
        return n

    async def smembers(self, key):
        return set(self.sets.get(key, set()))

    async def xadd(self, key, fields, **_):
        self._seq += 1
        entry_id = f"{self._seq}-0"
        self.streams.setdefault(key, []).append((entry_id, dict(fields)))
        return entry_id

    async def xread(self, streams, block=None, count=None):
        import asyncio as _asyncio

        (key, last), = streams.items()

        def after():
            seq = int(str(last).split("-")[0])
            return [e for e in self.streams.get(key, []) if int(e[0].split("-")[0]) > seq][: count or None]

        waited = 0.0
        found = after()
        while not found and block and waited * 1000 < block:
            await _asyncio.sleep(0.01)
            waited += 0.01
            found = after()
        return [[key, found]] if found else []


@pytest.fixture(autouse=True)
def _run_sessions_on_the_test_database():
    """Agent runs open their own database session (ADR 0068): on the test one."""
    with patch("app.agents.runtime.runs._session_factory", lambda: TestSessionLocal()):
        yield


@pytest.fixture(autouse=True)
def _mock_redis():
    """Provide a no-op Redis mock so rate limiting never blocks tests."""
    mock = AsyncMock()
    # Pipeline commands are synchronous/chained on redis-py's pipeline; only
    # execute() is awaited. Match that contract so requests create no unawaited
    # mock coroutines, while still reporting zero prior requests.
    pipe_mock = MagicMock()
    pipe_mock.zremrangebyscore = MagicMock(return_value=pipe_mock)
    pipe_mock.zcard = MagicMock(return_value=pipe_mock)
    pipe_mock.zadd = MagicMock(return_value=pipe_mock)
    pipe_mock.expire = MagicMock(return_value=pipe_mock)
    pipe_mock.execute = AsyncMock(return_value=[0, 0, True, True])
    mock.pipeline = lambda: pipe_mock
    # Key-value, hash and stream ops kept in memory: 2FA temp tokens, and the
    # agent runs (ADR 0068), which follow a run through a stream.
    store = _InMemoryRedis()
    mock.get = AsyncMock(side_effect=store.get)
    mock.set = AsyncMock(side_effect=store.set)
    mock.delete = AsyncMock(side_effect=store.delete)
    mock.expire = AsyncMock(return_value=True)
    mock.hset = AsyncMock(side_effect=store.hset)
    mock.eval = AsyncMock(side_effect=store.eval)
    mock.hgetall = AsyncMock(side_effect=store.hgetall)
    mock.xadd = AsyncMock(side_effect=store.xadd)
    mock.xread = AsyncMock(side_effect=store.xread)
    mock.sadd = AsyncMock(side_effect=store.sadd)
    mock.srem = AsyncMock(side_effect=store.srem)
    mock.smembers = AsyncMock(side_effect=store.smembers)

    async def _fake_get_redis():
        return mock

    # Reset the cached singleton so no real Redis connection leaks into tests
    import app.core.redis as redis_mod
    original = redis_mod._redis
    redis_mod._redis = None

    with patch("app.core.redis.get_redis", _fake_get_redis), \
         patch("app.core.rate_limit.get_redis", _fake_get_redis), \
         patch("app.services.session_service.get_redis", _fake_get_redis), \
         patch("app.api.two_factor.get_redis", _fake_get_redis):
        yield mock

    redis_mod._redis = original


@pytest.fixture(autouse=True)
def _no_external_fx_sync():
    """Prevent tests from hitting the real OpenExchangeRates API."""
    from app.services.fx_rate_service import reset_fx_failure_cache

    reset_fx_failure_cache()
    with patch("app.services.fx_rate_service.OpenExchangeRatesProvider") as provider_class:
        mock_provider = provider_class.return_value
        mock_provider.name = "test"
        mock_provider.fetch_latest = AsyncMock(return_value={})
        mock_provider.fetch_historical = AsyncMock(return_value={})
        yield
    reset_fx_failure_cache()


@pytest.fixture(autouse=True)
def recurring_detection_queue():
    """Syncs and imports queue a recurring detection run after they commit
    (ADR 0077). Never on a real broker in tests: this mock stands for it, and
    tests that check the queueing take it by name."""
    with patch("app.tasks.recurring_tasks.detect_recurring_on_new_transactions.delay") as delay:
        yield delay


@pytest.fixture(autouse=True)
def fiscal_documents_queue():
    """Issuing an invoice starts on its fiscal document after the commit (ADR
    0109). Never on a real broker in tests; tests run the job themselves."""
    with patch("app.tasks.fiscal_document_tasks.resolve_fiscal_documents.delay") as delay:
        yield delay


@pytest.fixture(autouse=True)
def _reset_provider_registry():
    """Reset the provider registry so local env config doesn't leak into tests."""
    from app.providers import _PROVIDERS

    original = dict(_PROVIDERS)
    _PROVIDERS.clear()
    yield
    _PROVIDERS.clear()
    _PROVIDERS.update(original)
