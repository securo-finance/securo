"""A synced transaction a person deleted: the bank sync never imports it again (#2277)."""
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.core.database import Base

#: Longest provider id a record holds.
EXTERNAL_ID_LENGTH = 255


class DeletedSyncedTransaction(Base):
    """The provider id of a synced row deleted from an account.

    Deleting the row drops its ``external_id``, and a provider that lists it
    again (a re-read window, a re-created entry) would otherwise bring it back
    as new. Gone with its account."""

    __tablename__ = "deleted_synced_transactions"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "external_id", name="uq_deleted_synced_transactions_key"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE")
    )
    external_id: Mapped[str] = mapped_column(String(EXTERNAL_ID_LENGTH))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
