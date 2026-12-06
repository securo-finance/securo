"""turn the routine tools on for agents that already exist (ADR 0070)

A tool that appears after an agent's tool list was written starts off for
that agent (ADR 0069). Routines are set up, read and changed from the chat
through the built-in server's tools; left off, no existing agent could do
any of it until someone found the Tools tab. These tools only read the
workspace's routines or propose changes that the person applies, so they
are turned on for every agent whose list was already written. An agent that
has a row for one of them (on or off) keeps it.

Revision ID: 154
Revises: 153
"""

import sqlalchemy as sa

from alembic import op

revision = "154"
down_revision = "153"
branch_labels = None
depends_on = None

SERVER = "securo"
TOOLS = (
    "list_routines",
    "read_routine_report",
    "propose_create_routine",
    "propose_update_routine",
    "propose_delete_routine",
    "propose_run_routine",
)


def upgrade() -> None:
    bind = op.get_bind()
    for tool in TOOLS:
        bind.execute(
            sa.text(
                "INSERT INTO agent_tools (agent_id, server, tool_name, enabled) "
                "SELECT a.id, CAST(:server AS VARCHAR), CAST(:tool AS VARCHAR), true FROM agents a "
                "WHERE a.tools_initialized "
                "AND NOT EXISTS (SELECT 1 FROM agent_tools t WHERE t.agent_id = a.id "
                "AND t.server = CAST(:server AS VARCHAR) AND t.tool_name = CAST(:tool AS VARCHAR))"
            ),
            {"server": SERVER, "tool": tool},
        )


def downgrade() -> None:
    # Rows can't tell a grant made here from one the owner made since, and
    # removing a tool someone chose would be the worse mistake: they stay.
    pass
