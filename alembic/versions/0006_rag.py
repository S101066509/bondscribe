"""Source versions, 384-dimensional chunks and atomic index generations."""

import sqlalchemy as sa
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision = "0006_rag"
down_revision = "0005_master"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "source_documents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("dataset", sa.String(8), nullable=False),
        sa.Column("bond_id", sa.Uuid(), sa.ForeignKey("bonds.id"), nullable=False),
        sa.Column(
            "raw_record_id", sa.Uuid(), sa.ForeignKey("raw_records.id"), nullable=False
        ),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("language", sa.String(16), nullable=False),
        sa.Column("source_url", sa.Text()),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("index_version", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("dataset", "bond_id", "content_hash"),
    )
    op.create_table(
        "chunks",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("dataset", sa.String(8), nullable=False),
        sa.Column("bond_id", sa.Uuid(), sa.ForeignKey("bonds.id"), nullable=False),
        sa.Column(
            "source_document_id",
            sa.Uuid(),
            sa.ForeignKey("source_documents.id"),
            nullable=False,
        ),
        sa.Column("index_version", sa.String(64), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("parent_text", sa.Text(), nullable=False),
        sa.Column("anchor", sa.String(200), nullable=False),
        sa.Column("text_hash", sa.String(64), nullable=False),
        sa.Column("embedding", Vector(384), nullable=False),
        sa.Column("model_revision", sa.String(80), nullable=False),
        sa.UniqueConstraint("source_document_id", "index_version", "ordinal"),
    )
    op.create_index(
        "ix_chunks_scope",
        "chunks",
        ["dataset", "bond_id", "source_document_id", "index_version"],
    )
    op.execute(
        "CREATE INDEX ix_chunks_fts ON chunks USING gin (to_tsvector('english', text))"
    )
    op.create_table(
        "index_manifests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("dataset", sa.String(8), nullable=False),
        sa.Column("bond_id", sa.Uuid(), sa.ForeignKey("bonds.id"), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("versions", pg.JSONB(), nullable=False),
        sa.Column("model_revision", sa.String(80), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("dataset", "bond_id", "generation"),
    )


def downgrade():
    for table in ["index_manifests", "chunks", "source_documents"]:
        op.drop_table(table)
