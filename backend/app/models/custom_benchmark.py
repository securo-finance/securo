import uuid
from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class CustomBenchmark(Base):
    """A workspace-owned blended benchmark composed of weighted market indices."""

    __tablename__ = "custom_benchmarks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True, nullable=False
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    components: Mapped[list["CustomBenchmarkComponent"]] = relationship(
        back_populates="benchmark",
        cascade="all, delete-orphan",
        order_by="CustomBenchmarkComponent.position",
        lazy="selectin",
    )


class CustomBenchmarkComponent(Base):
    """One weighted market index inside a custom blended benchmark."""

    __tablename__ = "custom_benchmark_components"
    __table_args__ = (
        UniqueConstraint(
            "benchmark_id",
            "provider",
            "symbol",
            name="uq_custom_benchmark_component_symbol",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True, nullable=False
    )
    benchmark_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("custom_benchmarks.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    exchange: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    weight: Mapped[Decimal] = mapped_column(Numeric(precision=6, scale=2), nullable=False)
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    benchmark: Mapped["CustomBenchmark"] = relationship(back_populates="components")
