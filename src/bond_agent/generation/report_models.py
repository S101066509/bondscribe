"""Derived report vectors never enter the primary-source evidence tables."""

from datetime import datetime
from uuid import UUID, uuid4

from pgvector.sqlalchemy import Vector
from sqlalchemy import DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from bond_agent.contracts import utcnow
from bond_agent.models import Base


class ReportIndex(Base):
    __tablename__ = "report_indexes"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("generated_documents.id"), index=True
    )
    dataset: Mapped[str] = mapped_column(String(8), index=True)
    index_key: Mapped[str] = mapped_column(String(64), unique=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    manifest_hash: Mapped[str] = mapped_column(String(64))
    policy_hash: Mapped[str] = mapped_column(String(64))
    chunk_count: Mapped[int] = mapped_column()
    status: Mapped[str] = mapped_column(String(16), default="pending")
    attempts: Mapped[int] = mapped_column(default=0)
    next_run_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    claim_token: Mapped[UUID | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class ReportChunk(Base):
    __tablename__ = "report_chunks"
    __table_args__ = (UniqueConstraint("index_id", "ordinal"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    index_id: Mapped[UUID] = mapped_column(
        ForeignKey("report_indexes.id", ondelete="CASCADE"), index=True
    )
    ordinal: Mapped[int] = mapped_column()
    text: Mapped[str] = mapped_column(Text)
    text_hash: Mapped[str] = mapped_column(String(64))
    embedding: Mapped[list] = mapped_column(Vector(384))
