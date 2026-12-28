"""Shared platform schema; domain modules extend this metadata."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from bond_agent.contracts import utcnow


class Base(DeclarativeBase):
    pass


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (UniqueConstraint("dataset", "dedupe_key"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    dedupe_key: Mapped[str] = mapped_column(String(256))
    status: Mapped[str] = mapped_column(String(32), default="queued", index=True)
    stage: Mapped[str] = mapped_column(String(80), default="等待處理")
    payload: Mapped[dict] = mapped_column(JSONB, default=dict)
    result: Mapped[dict] = mapped_column(JSONB, default=dict)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_run_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    lease_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    lease_token: Mapped[UUID | None] = mapped_column(nullable=True)
    worker_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    checkpoint_thread_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class UserAccount(Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("dataset", "username"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    username: Mapped[str] = mapped_column(String(40))
    password_hash: Mapped[str] = mapped_column(String(256))
    role: Mapped[str] = mapped_column(String(16))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class AuthSession(Base):
    __tablename__ = "auth_sessions"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    account_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    dataset: Mapped[str] = mapped_column(String(8))
    surface: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    actor_id: Mapped[str] = mapped_column(String(80))
    action: Mapped[str] = mapped_column(String(80))
    subject: Mapped[str] = mapped_column(String(200))
    detail: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class RawFile(Base):
    __tablename__ = "raw_records"
    __table_args__ = (UniqueConstraint("dataset", "source", "external_id", "sha256"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    source: Mapped[str] = mapped_column(String(40))
    external_id: Mapped[str] = mapped_column(String(200))
    sha256: Mapped[str] = mapped_column(String(64))
    path: Mapped[str] = mapped_column(String(500))
    media_type: Mapped[str] = mapped_column(String(80))
    evidence_kind: Mapped[str] = mapped_column(String(40), default="source_bytes")
    input_raw_record_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("raw_records.id"), nullable=True
    )
    input_record_index: Mapped[int | None] = mapped_column(nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class SourceConfig(Base):
    __tablename__ = "source_configs"
    __table_args__ = (UniqueConstraint("dataset", "source_id"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    source_id: Mapped[str] = mapped_column(String(40))
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    config: Mapped[dict] = mapped_column(JSONB, default=dict)
    schedule: Mapped[dict] = mapped_column(JSONB, default=dict)
    request_state: Mapped[dict] = mapped_column(JSONB, default=dict)
    cursor: Mapped[str | None] = mapped_column(String(200), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(String(80), nullable=True)


class SourceRun(Base):
    __tablename__ = "source_runs"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    source_id: Mapped[str] = mapped_column(String(40))
    event: Mapped[str] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(32))
    index_status: Mapped[str] = mapped_column(String(32), default="pending")
    details: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class CompanyTarget(Base):
    __tablename__ = "company_targets"
    __table_args__ = (UniqueConstraint("dataset", "cik"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8), index=True)
    cik: Mapped[str] = mapped_column(String(10))
    ticker: Mapped[str] = mapped_column(String(40), default="")
    name: Mapped[str] = mapped_column(String(200))
    year_from: Mapped[int] = mapped_column(Integer)
    year_to: Mapped[int] = mapped_column(Integer)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    excluded: Mapped[bool] = mapped_column(Boolean, default=False)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(80))
    last_job_id: Mapped[UUID | None] = mapped_column(ForeignKey("jobs.id"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class AutomationCase(Base):
    __tablename__ = "automation_cases"
    __table_args__ = (UniqueConstraint("dataset", "identity"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8), index=True)
    identity: Mapped[str] = mapped_column(String(64))
    target_id: Mapped[UUID | None] = mapped_column(ForeignKey("company_targets.id"))
    bond_id: Mapped[UUID | None] = mapped_column(ForeignKey("bonds.id"))
    raw_record_id: Mapped[UUID | None] = mapped_column(ForeignKey("raw_records.id"))
    url: Mapped[str] = mapped_column(String(2000), default="")
    title: Mapped[str] = mapped_column(String(200), default="")
    filename: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(32), default="needs_data", index=True)
    reason: Mapped[str] = mapped_column(String(80), default="")
    details: Mapped[dict] = mapped_column(JSONB, default=dict)
    attachments: Mapped[list] = mapped_column(JSONB, default=list)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class Issuer(Base):
    __tablename__ = "issuers"
    __table_args__ = (UniqueConstraint("dataset", "code"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    code: Mapped[str] = mapped_column(String(80))
    name: Mapped[str] = mapped_column(String(200))
    country: Mapped[str] = mapped_column(String(8))
    rating: Mapped[dict] = mapped_column(JSONB, default=dict)
    rating_revision: Mapped[int] = mapped_column(default=0)
    rating_sequence: Mapped[int] = mapped_column(default=0)
    rating_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class Bond(Base):
    __tablename__ = "bonds"
    __table_args__ = (UniqueConstraint("dataset", "code"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8), index=True)
    code: Mapped[str] = mapped_column(String(80))
    issuer_id: Mapped[UUID] = mapped_column(ForeignKey("issuers.id"))
    facts: Mapped[dict] = mapped_column(JSONB, default=dict)
    terms_revision: Mapped[int] = mapped_column(default=0)
    issue_ratings_revision: Mapped[int] = mapped_column(default=0)
    issuer_ratings_revision: Mapped[int] = mapped_column(default=0)
    checked_at_by_group: Mapped[dict] = mapped_column(JSONB, default=dict)
    sequences: Mapped[dict] = mapped_column(JSONB, default=dict)
    provenance: Mapped[dict] = mapped_column(JSONB, default=dict)
    last_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    required_index_generation: Mapped[int] = mapped_column(default=0)
    ready_index_generation: Mapped[int] = mapped_column(default=0)


class FactSnapshot(Base):
    __tablename__ = "fact_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "dataset",
            "subject_id",
            "group_name",
            "raw_record_id",
            name="uq_fact_observation_raw",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    subject_id: Mapped[UUID] = mapped_column()
    group_name: Mapped[str] = mapped_column(String(40))
    revision: Mapped[int] = mapped_column()
    sequence: Mapped[int] = mapped_column()
    content_hash: Mapped[str] = mapped_column(String(64))
    content: Mapped[dict] = mapped_column(JSONB)
    raw_record_id: Mapped[UUID] = mapped_column(ForeignKey("raw_records.id"))
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class ChangeOutbox(Base):
    __tablename__ = "change_events"
    __table_args__ = (UniqueConstraint("dataset", "event_key"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    event_key: Mapped[str] = mapped_column(String(64))
    bond_id: Mapped[UUID] = mapped_column(ForeignKey("bonds.id"))
    event_type: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


from pgvector.sqlalchemy import Vector
from sqlalchemy import Text


class SourceDocument(Base):
    __tablename__ = "source_documents"
    __table_args__ = (
        UniqueConstraint(
            "dataset", "bond_id", "source_key", "revision", name="uq_source_revision"
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    bond_id: Mapped[UUID] = mapped_column(ForeignKey("bonds.id"))
    raw_record_id: Mapped[UUID] = mapped_column(ForeignKey("raw_records.id"))
    source_key: Mapped[str] = mapped_column(String(64))
    supersedes_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("source_documents.id"), nullable=True
    )
    content_hash: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column()
    title: Mapped[str] = mapped_column(String(200))
    language: Mapped[str] = mapped_column(String(16))
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    lifecycle: Mapped[str] = mapped_column(String(32), default="active")
    required: Mapped[bool] = mapped_column(Boolean, default=False)
    parse_error: Mapped[dict] = mapped_column(JSONB, default=dict)
    replacement_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("source_documents.id"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), default="registered")
    index_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    chunking_policy: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class Chunk(Base):
    __tablename__ = "chunks"
    __table_args__ = (
        UniqueConstraint("source_document_id", "index_version", "ordinal"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    bond_id: Mapped[UUID] = mapped_column(ForeignKey("bonds.id"))
    source_document_id: Mapped[UUID] = mapped_column(ForeignKey("source_documents.id"))
    index_version: Mapped[str] = mapped_column(String(64))
    ordinal: Mapped[int] = mapped_column()
    text: Mapped[str] = mapped_column(Text)
    parent_text: Mapped[str] = mapped_column(Text)
    anchor: Mapped[str] = mapped_column(String(200))
    text_hash: Mapped[str] = mapped_column(String(64))
    embedding: Mapped[list] = mapped_column(Vector(384))
    model_revision: Mapped[str] = mapped_column(String(80))


class IndexManifest(Base):
    __tablename__ = "index_manifests"
    __table_args__ = (UniqueConstraint("dataset", "bond_id", "generation"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    bond_id: Mapped[UUID] = mapped_column(ForeignKey("bonds.id"))
    generation: Mapped[int] = mapped_column()
    versions: Mapped[list] = mapped_column(JSONB)
    model_revision: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class GeneratedDocument(Base):
    __tablename__ = "generated_documents"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    bond_id: Mapped[UUID] = mapped_column(ForeignKey("bonds.id"))
    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id"), unique=True)
    generation_key: Mapped[str] = mapped_column(String(64), unique=True)
    content_key: Mapped[str] = mapped_column(String(64), index=True)
    rebuild_seq: Mapped[int] = mapped_column(default=0)
    replaces_document_id: Mapped[UUID | None] = mapped_column(nullable=True)
    manifest: Mapped[dict] = mapped_column(JSONB)
    manifest_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default="review_required")
    content: Mapped[dict] = mapped_column(JSONB)
    content_hash: Mapped[str] = mapped_column(String(64))
    validation: Mapped[dict] = mapped_column(JSONB)
    model: Mapped[dict] = mapped_column(JSONB)
    draft_refs: Mapped[dict] = mapped_column(JSONB)
    published_refs: Mapped[dict] = mapped_column(JSONB, default=dict)
    prepared_refs: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class RebuildRequest(Base):
    __tablename__ = "document_rebuilds"
    __table_args__ = (UniqueConstraint("dataset", "bond_id", "request_id"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    bond_id: Mapped[UUID] = mapped_column(ForeignKey("bonds.id"))
    document_id: Mapped[UUID] = mapped_column(ForeignKey("generated_documents.id"))
    request_id: Mapped[UUID] = mapped_column()
    payload_hash: Mapped[str] = mapped_column(String(64))
    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id"))
    actor_id: Mapped[str] = mapped_column(String(80))
    reason: Mapped[str] = mapped_column(Text)


class ReviewRecord(Base):
    __tablename__ = "review_decisions"
    id: Mapped[UUID] = mapped_column(primary_key=True)
    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("generated_documents.id"), unique=True
    )
    dataset: Mapped[str] = mapped_column(String(8))
    reviewer_id: Mapped[str] = mapped_column(String(80))
    action: Mapped[str] = mapped_column(String(16))
    comment: Mapped[str] = mapped_column(Text)
    manifest_hash: Mapped[str] = mapped_column(String(64))
    content_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    applied_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class AutoPublication(Base):
    """A server validation authority, separate from a person's review decision."""

    __tablename__ = "auto_publications"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("generated_documents.id"), unique=True
    )
    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id"))
    dataset: Mapped[str] = mapped_column(String(8))
    manifest_hash: Mapped[str] = mapped_column(String(64))
    content_hash: Mapped[str] = mapped_column(String(64))
    model_config_hash: Mapped[str] = mapped_column(String(64))
    validator_version: Mapped[str] = mapped_column(String(80))
    policy_version: Mapped[str] = mapped_column(String(80))
    artifact_refs: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    applied_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        Index(
            "ix_conversations_owner_state",
            "dataset",
            "actor_id",
            "deleted_at",
            "archived_at",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    actor_id: Mapped[str] = mapped_column(String(80), index=True)
    title: Mapped[str] = mapped_column(String(100))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class ChatTurn(Base):
    __tablename__ = "chat_turns"
    __table_args__ = (UniqueConstraint("dataset", "actor_id", "request_id"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    actor_id: Mapped[str] = mapped_column(String(80))
    request_id: Mapped[UUID] = mapped_column()
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id"))
    payload_hash: Mapped[str] = mapped_column(String(64))
    question: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32), default="streaming")
    result: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class AnswerCache(Base):
    __tablename__ = "answer_cache"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    dataset: Mapped[str] = mapped_column(String(8))
    manifest_hash: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict] = mapped_column(JSONB)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SourceOperation(Base):
    __tablename__ = "source_operations"
    __table_args__ = (UniqueConstraint("dataset", "request_id"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    request_id: Mapped[UUID] = mapped_column()
    payload_hash: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class SourcePolicy(Base):
    """Explicit administration belongs to a logical source, not its bytes."""

    __tablename__ = "source_policies"
    __table_args__ = (UniqueConstraint("dataset", "bond_id", "source_key"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dataset: Mapped[str] = mapped_column(String(8))
    bond_id: Mapped[UUID] = mapped_column(ForeignKey("bonds.id"))
    source_key: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(32), default="active")
    replacement_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("source_documents.id"), nullable=True
    )
    revision: Mapped[int] = mapped_column(default=0)
    reason: Mapped[str] = mapped_column(String(2000), default="")
    actor_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


# Register derived report tables in the shared application metadata.
from bond_agent.generation import report_models as _report_models  # noqa: F401
