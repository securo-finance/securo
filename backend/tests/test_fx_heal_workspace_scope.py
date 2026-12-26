"""The FX healers name the workspace they run for (#2114).

The daily `restamp_fallback_fx` runs once per workspace and used to leave the
workspace to the row security policy, whose second arm ("or shared with me")
is an OR no index can serve: on staging that was a full scan of 3.53M
transactions per workspace, about 45 min of scans a day. Naming the workspace as
a plain equality gives the planner the `workspace_id` index, while a session
bound to no workspace keeps reading exactly what it always read.
"""
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import row_security
from app.tasks import fx_backfill_tasks, fx_rate_tasks


def _named_workspace(statement) -> uuid.UUID | None:
    """The workspace the statement filters by, if it filters by one."""
    for value in statement.compile().params.values():
        if isinstance(value, uuid.UUID):
            return value
    return None


def _bind(session: AsyncSession, workspace_id: uuid.UUID) -> None:
    session.sync_session.info[row_security._WORKSPACE] = workspace_id


def test_the_fallback_heal_names_the_workspace_it_runs_for():
    session = AsyncSession()
    assert _named_workspace(fx_rate_tasks._candidates_to_heal(session)) is None

    workspace_id = uuid.uuid4()
    _bind(session, workspace_id)
    assert _named_workspace(fx_rate_tasks._candidates_to_heal(session)) == workspace_id


def test_the_backfill_names_the_workspace_it_runs_for():
    session = AsyncSession()
    assert _named_workspace(fx_backfill_tasks._unstamped_transactions(session)) is None

    workspace_id = uuid.uuid4()
    _bind(session, workspace_id)
    assert _named_workspace(fx_backfill_tasks._unstamped_transactions(session)) == workspace_id
