"""Immutable drafts, rebuild identity and durable review decisions."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision = "0007_documents"
down_revision = "0006_rag"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "generated_documents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("dataset", sa.String(8), nullable=False),
        sa.Column("bond_id", sa.Uuid(), sa.ForeignKey("bonds.id"), nullable=False),
        sa.Column(
            "job_id", sa.Uuid(), sa.ForeignKey("jobs.id"), nullable=False, unique=True
        ),
        sa.Column("generation_key", sa.String(64), nullable=False, unique=True),
        sa.Column("content_key", sa.String(64), nullable=False),
        sa.Column("rebuild_seq", sa.Integer(), nullable=False),
        sa.Column("replaces_document_id", sa.Uuid()),
        sa.Column("manifest", pg.JSONB(), nullable=False),
        sa.Column("manifest_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("content", pg.JSONB(), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("validation", pg.JSONB(), nullable=False),
        sa.Column("model", pg.JSONB(), nullable=False),
        sa.Column("draft_refs", pg.JSONB(), nullable=False),
        sa.Column("published_refs", pg.JSONB(), nullable=False),
        sa.Column("prepared_refs", pg.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_generated_documents_content_key", "generated_documents", ["content_key"]
    )
    op.create_table(
        "document_rebuilds",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("dataset", sa.String(8), nullable=False),
        sa.Column("bond_id", sa.Uuid(), sa.ForeignKey("bonds.id"), nullable=False),
        sa.Column(
            "document_id",
            sa.Uuid(),
            sa.ForeignKey("generated_documents.id"),
            nullable=False,
        ),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("jobs.id"), nullable=False),
        sa.Column("actor_id", sa.String(80), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.UniqueConstraint("dataset", "bond_id", "request_id"),
    )
    op.create_table(
        "review_decisions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "document_id",
            sa.Uuid(),
            sa.ForeignKey("generated_documents.id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("dataset", sa.String(8), nullable=False),
        sa.Column("reviewer_id", sa.String(80), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("comment", sa.Text(), nullable=False),
        sa.Column("manifest_hash", sa.String(64), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("applied_at", sa.DateTime(timezone=True)),
    )


def downgrade():
    for t in ["review_decisions", "document_rebuilds", "generated_documents"]:
        op.drop_table(t)
