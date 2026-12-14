"""The workspace boundary, enforced by Postgres as well (ADR 0043).

With ROW_SECURITY_ENABLED the app connects as a role that owns nothing and
can't bypass row security, and every transaction carries the workspace it works
for in `app.workspace_id`. The policies let through only that workspace's rows,
so a query that forgot its filter finds nothing instead of someone else's data.
Without a workspace, covered tables are empty.

Services commit in the middle of a request, which ends a transaction-local
setting, so the workspace lives on the session and is sent again each time a
transaction begins. Off, nothing here sends a statement.
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import ColumnElement, Connection, Table, event, select, text, true
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from app.core.config import get_settings

_WORKSPACE = "row_security_workspace_id"
_USER = "row_security_user_id"

_SET = text(
    "SELECT set_config('app.workspace_id', :workspace, true), set_config('app.user_id', :user, true)"
)

#: Tables with ``workspace_id`` that have no policy yet, and why.
NOT_COVERED: dict[str, str] = {
    "workspace_members": "read to find out which workspace a request may enter",
    "access_tokens": "read by hash before any workspace is known",
    "workspace_invitations": "read by token hash before any workspace is known",
    "groups": "shared with members in other workspaces",
    "group_members": "shared with members in other workspaces",
    "group_settlements": "shared with members in other workspaces",
    "transaction_splits": "shared with members in other workspaces",
}

#: Tables scoped through a parent that is covered: table -> (FK column, parent).
VIA_PARENT: dict[str, tuple[str, str]] = {
    "agent_knowledge_docs": ("agent_id", "agents"),
    "agent_knowledge_chunks": ("agent_id", "agents"),
    "agent_messages": ("conversation_id", "agent_conversations"),
    "agent_tools": ("agent_id", "agents"),
    "collection_accounts": ("collection_id", "collections"),
    "collection_asset_groups": ("collection_id", "collections"),
    "institutions": ("connection_id", "bank_connections"),
    "plugin_connection_routines": ("connection_id", "plugin_connections"),
}

#: Rows a job is given by id alone. `row_workspace` answers which workspace one
#: belongs to, and nothing else about it.
LOOKUP_TABLES = ("agents", "bank_connections", "document_extractions", "plugin_connections")


def enabled() -> bool:
    return get_settings().row_security_enabled


@event.listens_for(Session, "after_begin")
def _send_workspace(session: Session, _transaction: Any, connection: Connection) -> None:
    if _WORKSPACE not in session.info or connection.dialect.name != "postgresql":
        return
    connection.execute(_SET, _values(session.info))


def _values(info: dict) -> dict[str, str]:
    return {"workspace": str(info[_WORKSPACE]), "user": str(info.get(_USER) or "")}


async def bind_workspace(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID | None = None
) -> None:
    """Make this session work for one workspace from here on, including the
    transaction already open."""
    if not enabled():
        return
    info = session.sync_session.info
    info[_WORKSPACE] = workspace_id
    info[_USER] = user_id
    if session.in_transaction() and session.get_bind().dialect.name == "postgresql":
        await session.execute(_SET, _values(info))


@asynccontextmanager
async def bound(session: AsyncSession, workspace_id: uuid.UUID) -> AsyncGenerator[None]:
    """Work for one workspace inside the block, then go back to what the session
    worked for before (none, for an operator's request)."""
    if not enabled():
        yield
        return
    info = session.sync_session.info
    before = {key: info[key] for key in (_WORKSPACE, _USER) if key in info}
    await bind_workspace(session, workspace_id)
    try:
        yield
    finally:
        info.pop(_WORKSPACE, None)
        info.pop(_USER, None)
        info.update(before)
        if session.in_transaction() and session.get_bind().dialect.name == "postgresql":
            values = _values(info) if _WORKSPACE in info else {"workspace": "", "user": ""}
            await session.execute(_SET, values)


def bound_to(session: AsyncSession) -> uuid.UUID | None:
    """The workspace this session works for, if it is bound to one."""
    return session.sync_session.info.get(_WORKSPACE)


def in_session_workspace(
    session: AsyncSession, workspace_column: Any
) -> ColumnElement[bool]:
    """`workspace_column` holds the workspace this session works for.

    Always true for a session bound to none, which reads what it always read.
    The policy already decides which rows a session may see, but its second arm
    (``or shared with me``) is an OR, and no index can serve an OR: a job that
    runs once per workspace and leaves the filter to the policy scans the whole
    table each time (#2114). Naming the workspace as a plain equality gives the
    planner a qual the ``workspace_id`` index answers.
    """
    workspace_id = bound_to(session)
    return true() if workspace_id is None else workspace_column == workspace_id


def scoped_maker(session_maker: Any, workspace_id: uuid.UUID) -> async_sessionmaker:
    """The same session maker, with every session bound to one workspace."""
    options: dict[str, Any] = {**session_maker.kw, "info": {_WORKSPACE: workspace_id}}
    return async_sessionmaker(**options)


async def workspace_makers(session_maker: Any) -> list[Any]:
    """The session makers a job that covers every workspace runs through.

    Off, that is the one it has, and the job reads everything at once as it
    always did. On, there is one per workspace, so the job can only ever touch
    one workspace's rows at a time.
    """
    if not enabled():
        return [session_maker]
    from app.models.workspace import Workspace

    async with session_maker() as session:
        ids = (await session.scalars(select(Workspace.id).order_by(Workspace.id))).all()
    return [scoped_maker(session_maker, workspace_id) for workspace_id in ids]


async def maker_for_row(session_maker: Any, table: str, row_id: uuid.UUID) -> Any:
    """The session maker for a job that was given one row's id."""
    if not enabled():
        return session_maker
    if table not in LOOKUP_TABLES:
        raise ValueError(f"{table} is not a lookup table")
    async with session_maker() as session:
        workspace_id = await session.scalar(
            text("SELECT securo_row_workspace(:table, :id)"), {"table": table, "id": row_id}
        )
    # A row that is gone has no workspace: the job runs unbound and finds nothing.
    return session_maker if workspace_id is None else scoped_maker(session_maker, workspace_id)


async def provider_connection_ids(
    session: AsyncSession, provider: str, external_id: str
) -> list[uuid.UUID]:
    """The bank connections a provider's own id names, in any workspace.

    For a caller that knows no workspace yet, like a provider's webhook. On,
    the policy would hide every row from an unbound session, so a definer
    function answers with the ids alone.
    """
    if not enabled():
        from app.models.bank_connection import BankConnection

        found = await session.scalars(
            select(BankConnection.id).where(
                BankConnection.provider == provider,
                BankConnection.external_id == external_id,
            )
        )
        return list(found)
    found = await session.scalars(
        text("SELECT securo_provider_connections(:provider, :external)"),
        {"provider": provider, "external": external_id},
    )
    return [uuid.UUID(str(value)) for value in found]


async def plugin_commit_in_use(session: AsyncSession, plugin_id: str, commit: str) -> bool:
    """Whether any workspace still runs a plugin at this commit.

    The plugin runner and the logos are shared by the whole instance, so the
    session's own workspace isn't enough to decide that nobody needs them. On,
    a definer function answers yes or no across all of them, and nothing else.
    """
    if enabled() and session.get_bind().dialect.name == "postgresql":
        return bool(await session.scalar(
            text("SELECT securo_plugin_commit_in_use(:plugin, :commit)"),
            {"plugin": plugin_id, "commit": commit},
        ))
    from app.models.workspace_plugin import WorkspacePlugin

    found = await session.scalar(
        select(WorkspacePlugin.id)
        .where(WorkspacePlugin.plugin_id == plugin_id, WorkspacePlugin.commit == commit)
        .limit(1)
    )
    return found is not None


async def row_workspace(session: AsyncSession, table: str, row_id: uuid.UUID) -> uuid.UUID | None:
    """The workspace one row of a lookup table belongs to (None when off or gone)."""
    if not enabled():
        return None
    if table not in LOOKUP_TABLES:
        raise ValueError(f"{table} is not a lookup table")
    return await session.scalar(
        text("SELECT securo_row_workspace(:table, :id)"), {"table": table, "id": row_id}
    )


# --- What the owner sets up ---------------------------------------------------

def covered_tables(tables: dict[str, Table]) -> list[str]:
    own = [n for n, t in tables.items() if "workspace_id" in t.c and n not in NOT_COVERED]
    return sorted(own + [n for n in VIA_PARENT if n in tables])


#: The definer functions `apply-row-security` creates, by signature. A release
#: that adds one needs `apply-row-security` run again; startup checks for them.
DEFINER_FUNCTIONS = (
    "securo_row_workspace(text, uuid)",
    "securo_shared_with_viewer()",
    "securo_shared_classification()",
    "securo_provider_connections(text, text)",
    "securo_plugin_commit_in_use(text, text)",
    "securo_owned_bank_connections(uuid)",
    "securo_owned_assistant_messages(uuid, timestamptz, timestamptz)",
)


def setup_statements(tables: dict[str, Table], role: str, schema: str, quote: Any) -> list[str]:
    """Everything that makes `role` a restricted one. Safe to run again: it is
    run after every migration, so a new table is covered as it arrives."""
    sch, rol = quote(schema), quote(role)
    current = "NULLIF(current_setting('app.workspace_id', true), '')::uuid"
    viewer = "NULLIF(current_setting('app.user_id', true), '')::uuid"
    # A category line whose category leaves it out of income and expense.
    outside = "COALESCE(c.treat_as_transfer OR c.is_ignored, false)"
    # A credit whose own category makes it money back (`is_money_back`).
    money_back = "(t.type = 'credit' AND NOT COALESCE(rc.is_income, true))"
    out = [
        f"GRANT USAGE ON SCHEMA {sch} TO {rol}",
        f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {sch} TO {rol}",
    ]
    for name in sorted(tables):
        out.append(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {sch}.{quote(name)} TO {rol}")
    # Definer functions run as the owner, with a fixed search path, and answer
    # one narrow question each. Only the restricted role may call them.
    branches = " ".join(
        f"WHEN '{n}' THEN RETURN (SELECT workspace_id FROM {sch}.{quote(n)} WHERE id = p_id);"
        for n in LOOKUP_TABLES
    )
    out += [
        f"CREATE OR REPLACE FUNCTION {sch}.securo_row_workspace(p_table text, p_id uuid) RETURNS uuid "
        "LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $f$ "
        f"BEGIN CASE p_table {branches} ELSE RETURN NULL; END CASE; END $f$",
        # The same rule as shared_scope.viewer_member_predicate.
        f"CREATE OR REPLACE FUNCTION {sch}.securo_shared_with_viewer() RETURNS SETOF uuid "
        "LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $f$ "
        f"SELECT s.transaction_id FROM {sch}.transaction_splits s "
        f"JOIN {sch}.group_members m ON m.id = s.group_member_id "
        f"JOIN {sch}.groups g ON g.id = m.group_id "
        f"WHERE m.linked_user_id = {viewer} "
        f"OR (m.is_self AND g.user_id = {viewer}) $f$",
        # How the rows shared with the viewer from another workspace are
        # classified by their owner (issue #2080): the categories and category
        # lines stay hidden (ADR 0043), so this answers only what the totals
        # and list filters ask of them. One row per shared row that has a
        # transfer-like or ignored category of its own, or category lines
        # (ADR 0017): the row category's two flags, whether any line counts
        # (NULL without lines), and how much of the lines is transfer-like and
        # how much is out of income and expense. For a credit, also whether it
        # is money back on spending rather than income (#1177), and how much of
        # its counting lines is. No category ids or names. Dropped first:
        # CREATE OR REPLACE cannot add a column to what a function returns.
        # New columns go last, so a process on the previous version, which
        # names the ones it knows by position, keeps reading it.
        f"DROP FUNCTION IF EXISTS {sch}.securo_shared_classification()",
        f"CREATE FUNCTION {sch}.securo_shared_classification() "
        "RETURNS TABLE (transaction_id uuid, transfer boolean, ignored boolean, "
        "lines_counting boolean, transfer_amount numeric, outside_amount numeric, "
        "money_back boolean, money_back_amount numeric) "
        "LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $f$ "
        "SELECT t.id, COALESCE(rc.treat_as_transfer, false), COALESCE(rc.is_ignored, false), "
        f"bool_or(NOT {outside}) FILTER (WHERE l.id IS NOT NULL), "
        "sum(l.amount) FILTER (WHERE c.treat_as_transfer), "
        f"sum(l.amount) FILTER (WHERE l.id IS NOT NULL AND {outside}), "
        f"{money_back} AND count(l.id) = 0, "
        f"sum(l.amount) FILTER (WHERE t.type = 'credit' AND NOT c.is_income AND NOT {outside}) "
        f"FROM {sch}.transactions t "
        f"LEFT JOIN {sch}.categories rc ON rc.id = t.category_id "
        f"LEFT JOIN {sch}.transaction_category_lines l ON l.transaction_id = t.id "
        f"LEFT JOIN {sch}.categories c ON c.id = l.category_id "
        f"WHERE t.id IN (SELECT {sch}.securo_shared_with_viewer()) "
        f"AND t.workspace_id IS DISTINCT FROM {current} "
        "GROUP BY t.id, rc.treat_as_transfer, rc.is_ignored, rc.is_income "
        f"HAVING COALESCE(rc.treat_as_transfer OR rc.is_ignored, false) OR {money_back} "
        "OR count(l.id) > 0 $f$",
        # Which bank connections a provider's own id for them names, for a
        # webhook that knows nothing else (issue #2210). Their ids and nothing
        # else; `securo_row_workspace` then binds each one's workspace.
        f"CREATE OR REPLACE FUNCTION {sch}.securo_provider_connections(p_provider text, p_external text) "
        "RETURNS SETOF uuid "
        "LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $f$ "
        f"SELECT id FROM {sch}.bank_connections "
        "WHERE provider = p_provider AND external_id = p_external $f$",
        # Whether any workspace runs a plugin at a commit, before its code and
        # logos leave the instance. Yes or no, never which workspace.
        f"CREATE OR REPLACE FUNCTION {sch}.securo_plugin_commit_in_use(p_plugin text, p_commit text) "
        "RETURNS boolean "
        "LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $f$ "
        f"SELECT EXISTS (SELECT 1 FROM {sch}.workspace_plugins "
        "WHERE plugin_id = p_plugin AND commit = p_commit) $f$",
        # How many bank connections the workspaces a user created hold, for the
        # quota (ADR 0049). A count and nothing else: returning rows here would
        # be a hole in the boundary.
        f"CREATE OR REPLACE FUNCTION {sch}.securo_owned_bank_connections(p_user uuid) RETURNS bigint "
        "LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $f$ "
        f"SELECT count(*) FROM {sch}.bank_connections c "
        f"JOIN {sch}.workspaces w ON w.id = c.workspace_id "
        "WHERE w.created_by_user_id = p_user AND NOT w.is_archived $f$",
        # How many messages people sent, answered by the instance's own LLM,
        # in the workspaces a user created over one range, for the monthly
        # assistant limit (ADR 0053). A count as well, and nothing else.
        f"CREATE OR REPLACE FUNCTION {sch}.securo_owned_assistant_messages("
        "p_user uuid, p_from timestamptz, p_to timestamptz) RETURNS bigint "
        "LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $f$ "
        f"SELECT count(*) FROM {sch}.agent_messages m "
        f"JOIN {sch}.agent_conversations c ON c.id = m.conversation_id "
        f"JOIN {sch}.workspaces w ON w.id = c.workspace_id "
        "WHERE w.created_by_user_id = p_user AND m.role = 'user' AND m.instance_llm "
        "AND m.created_at >= p_from AND m.created_at < p_to $f$",
    ]
    for signature in DEFINER_FUNCTIONS:
        out.append(f"REVOKE ALL ON FUNCTION {sch}.{signature} FROM PUBLIC")
        out.append(f"GRANT EXECUTE ON FUNCTION {sch}.{signature} TO {rol}")
    for name in covered_tables(tables):
        table = f"{sch}.{quote(name)}"
        if name in VIA_PARENT:
            column, parent = VIA_PARENT[name]
            rule = f"{column} IN (SELECT id FROM {sch}.{quote(parent)} WHERE workspace_id = {current})"
        else:
            rule = f"workspace_id = {current}"
        out += [
            f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
            f"DROP POLICY IF EXISTS securo_workspace ON {table}",
            f"CREATE POLICY securo_workspace ON {table} TO {rol} USING ({rule}) WITH CHECK ({rule})",
        ]
    # A member's share of an expense that lives in another workspace: read only.
    if "transactions" in tables:
        table = f"{sch}.transactions"
        out += [
            f"DROP POLICY IF EXISTS securo_shared ON {table}",
            f"CREATE POLICY securo_shared ON {table} FOR SELECT TO {rol} "
            f"USING (id IN (SELECT {sch}.securo_shared_with_viewer()))",
        ]
    return out


_ROLE_CHECK = text(
    "SELECT r.rolsuper OR r.rolbypassrls OR EXISTS ("
    " SELECT 1 FROM pg_class c WHERE c.relname = 'transactions' AND c.relkind = 'r'"
    " AND c.relnamespace = current_schema()::regnamespace"
    " AND pg_has_role(current_user, c.relowner, 'MEMBER')) AS bypasses,"
    " COALESCE((SELECT c.relrowsecurity FROM pg_class c WHERE c.relname = 'transactions'"
    " AND c.relkind = 'r' AND c.relnamespace = current_schema()::regnamespace), false) AS covered"
    " FROM pg_roles r WHERE r.rolname = current_user"
)


async def check_connection(session: AsyncSession) -> None:
    """Refuse to run believing in a boundary that isn't there."""
    if not enabled():
        return
    if session.get_bind().dialect.name != "postgresql":
        raise RuntimeError("ROW_SECURITY_ENABLED needs PostgreSQL")
    bypasses, covered = (await session.execute(_ROLE_CHECK)).one()
    if bypasses:
        raise RuntimeError(
            "ROW_SECURITY_ENABLED is on, but DATABASE_URL connects as a role that bypasses row "
            "security (a superuser, BYPASSRLS, or the owner of the tables)."
        )
    if not covered:
        raise RuntimeError(
            "ROW_SECURITY_ENABLED is on, but the policies are not set up. Run "
            "`python -m app.cli apply-row-security <role>` as the owner of the tables."
        )
    missing = [
        signature
        for signature in DEFINER_FUNCTIONS
        if not await session.scalar(
            text(
                "SELECT to_regprocedure(:fn) IS NOT NULL"
                " AND has_function_privilege(to_regprocedure(:fn), 'EXECUTE')"
            ),
            {"fn": signature},
        )
    ]
    if missing:
        raise RuntimeError(
            "ROW_SECURITY_ENABLED is on, but this release needs functions the database doesn't "
            f"have yet ({', '.join(missing)}). Run `python -m app.cli apply-row-security <role>` "
            "again as the owner of the tables."
        )
