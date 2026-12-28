"""Add derived report indexes without rewriting primary evidence or reports."""

import sqlalchemy as sa
from pgvector.sqlalchemy import Vector

from alembic import op

revision = "0021_report_search"
down_revision = "0020_automation"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "report_indexes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "document_id",
            sa.Uuid(),
            sa.ForeignKey("generated_documents.id"),
            nullable=False,
        ),
        sa.Column("dataset", sa.String(8), nullable=False),
        sa.Column("index_key", sa.String(64), nullable=False, unique=True),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("manifest_hash", sa.String(64), nullable=False),
        sa.Column("policy_hash", sa.String(64), nullable=False),
        sa.Column("chunk_count", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("error_code", sa.String(80)),
        sa.Column("claim_token", sa.Uuid()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_report_indexes_document_id", "report_indexes", ["document_id"])
    op.create_index("ix_report_indexes_dataset", "report_indexes", ["dataset"])
    op.create_table(
        "report_chunks",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "index_id",
            sa.Uuid(),
            sa.ForeignKey("report_indexes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("text_hash", sa.String(64), nullable=False),
        sa.Column("embedding", Vector(384), nullable=False),
        sa.UniqueConstraint("index_id", "ordinal"),
    )
    op.create_index("ix_report_chunks_index_id", "report_chunks", ["index_id"])


def downgrade():
    # Derived vectors can be rebuilt; publication and original evidence survive.
    op.drop_table("report_chunks")
    op.drop_table("report_indexes")
