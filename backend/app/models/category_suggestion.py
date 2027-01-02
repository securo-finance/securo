import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, SmallInteger, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class CategoryFallbackSettings(Base):
    """What happens to a transaction no categorization rule matched (ADR 0076).

    No row, or no agent, means nothing happens: the transaction stays
    uncategorized, as it always did. With an agent picked, the agent reads
    the transactions the rules left without a category and either suggests
    one (`mode="suggest"`, a person accepts or rejects it) or sets it
    (`mode="apply"`).
    """

    __tablename__ = "category_fallback_settings"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), unique=True, index=True
    )
    # No foreign key on purpose: the agents models are imported only while
    # that module is on, and a key here would tie the core schema to them. An
    # agent deleted since reads as no agent: nothing happens.
    agent_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    # "suggest" or "apply"
    mode: Mapped[str] = mapped_column(String(10), default="suggest", server_default="suggest")
    # When the agent was picked. The background pass only reads transactions
    # created since, so switching this on never sends the whole history to a
    # model; older ones go only when someone asks for them ("Run now").
    enabled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class CategorySuggestion(Base):
    """What the agent answered for one transaction the rules left uncategorized.

    One row per transaction, written the first time the agent reads it, so a
    transaction is never sent twice. `category_id` empty means the agent had
    no answer. `status`: pending (waiting for a person), applied (set by the
    agent in apply mode), accepted, corrected (a person picked another
    category, or filed it along with a similar one), rejected, or none (no
    answer).

    `final_category_id` is what the person chose when they decided it: the
    record the agent reads back as past decisions, so it learns from the
    corrections without a rule.
    """

    __tablename__ = "category_suggestions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="CASCADE"), unique=True
    )
    category_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("categories.id", ondelete="SET NULL"), nullable=True
    )
    final_category_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("categories.id", ondelete="SET NULL"), nullable=True
    )
    # 0 to 100, as the agent put it.
    confidence: Mapped[Optional[int]] = mapped_column(SmallInteger, nullable=True)
    status: Mapped[str] = mapped_column(String(10), default="pending", server_default="pending")
    agent_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Set here too, to the microsecond: the notification asks again when a
    # newer suggestion arrives, and two runs within one second must differ.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=lambda: datetime.now(timezone.utc)
    )
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
