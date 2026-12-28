"""Bond identities, immutable facts and transactional outbox."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision = "0005_master"
down_revision = "0004_sources"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "issuers",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("dataset", sa.String(8), nullable=False),
        sa.Column("code", sa.String(80), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("country", sa.String(8), nullable=False),
        sa.Column("rating", pg.JSONB(), nullable=False),
        sa.Column("rating_revision", sa.Integer(), nullable=False),
        sa.Column("rating_sequence", sa.Integer(), nullable=False),
        sa.UniqueConstraint("dataset", "code"),
    )
    op.create_table(
        "bonds",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("dataset", sa.String(8), nullable=False),
        sa.Column("code", sa.String(80), nullable=False),
        sa.Column("issuer_id", sa.Uuid(), sa.ForeignKey("issuers.id"), nullable=False),
        sa.Column("facts", pg.JSONB(), nullable=False),
        *[
            sa.Column(k, sa.Integer(), nullable=False)
            for k in [
                "terms_revision",
                "issue_ratings_revision",
                "issuer_ratings_revision",
                "required_index_generation",
                "ready_index_generation",
            ]
        ],
        sa.Column("sequences", pg.JSONB(), nullable=False),
        sa.Column("provenance", pg.JSONB(), nullable=False),
        sa.Column("last_checked_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("dataset", "code"),
    )
    op.create_index("ix_bonds_dataset", "bonds", ["dataset"])
    op.create_table(
        "fact_snapshots",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("dataset", sa.String(8), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("group_name", sa.String(40), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("content", pg.JSONB(), nullable=False),
        sa.Column(
            "raw_record_id", sa.Uuid(), sa.ForeignKey("raw_records.id"), nullable=False
        ),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "dataset", "subject_id", "group_name", "content_hash", "sequence"
        ),
    )
    op.create_table(
        "change_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("dataset", sa.String(8), nullable=False),
        sa.Column("event_key", sa.String(64), nullable=False),
        sa.Column("bond_id", sa.Uuid(), sa.ForeignKey("bonds.id"), nullable=False),
        sa.Column("event_type", sa.String(40), nullable=False),
        sa.Column("payload", pg.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("dataset", "event_key"),
    )


def downgrade():
    for table in ["change_events", "fact_snapshots", "bonds", "issuers"]:
        op.drop_table(table)
