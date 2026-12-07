"""State of the recurring detection that runs when transactions land (ADR 0076)."""
import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import JSON, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.core.database import Base


class RecurringDismissal(Base):
    """A detected recurring pattern a person deleted: never created again."""

    __tablename__ = "recurring_dismissals"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "merchant_key", "direction", name="uq_recurring_dismissals_key"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    merchant_key: Mapped[str] = mapped_column(String(255))
    # The record's type: "debit" or "credit".
    direction: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class RecurringDetectionState(Base):
    """When the detection last ran in a workspace, for the 24 hour debounce,
    and the accounts a debounced sync left for the next run. Its row is also
    the lock that keeps a run and a deletion of a detected record apart."""

    __tablename__ = "recurring_detection_states"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        index=True,
        unique=True,
    )
    last_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Ids (as text) of accounts whose new transactions a debounced sync did not
    # read; null when none wait.
    pending_account_ids: Mapped[Optional[list]] = mapped_column(JSON(none_as_null=True), nullable=True)
