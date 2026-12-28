"""Durable company discovery targets and recoverable source cases."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision = "0020_automation"
down_revision = "0019_automatic_publication"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "company_targets",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("dataset", sa.String(8), nullable=False),
        sa.Column("cik", sa.String(10), nullable=False),
        sa.Column("ticker", sa.String(40), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("year_from", sa.Integer(), nullable=False),
        sa.Column("year_to", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("excluded", sa.Boolean(), nullable=False),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("last_success_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.String(80)),
        sa.Column("last_job_id", sa.Uuid(), sa.ForeignKey("jobs.id")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("dataset", "cik"),
    )
    op.create_index("ix_company_targets_dataset", "company_targets", ["dataset"])
    op.create_table(
        "automation_cases",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("dataset", sa.String(8), nullable=False),
        sa.Column("identity", sa.String(64), nullable=False),
        sa.Column("target_id", sa.Uuid(), sa.ForeignKey("company_targets.id")),
        sa.Column("bond_id", sa.Uuid(), sa.ForeignKey("bonds.id")),
        sa.Column("raw_record_id", sa.Uuid(), sa.ForeignKey("raw_records.id")),
        sa.Column("url", sa.String(2000), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("filename", sa.String(200), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("reason", sa.String(80), nullable=False),
        sa.Column("details", pg.JSONB(), nullable=False),
        sa.Column("attachments", pg.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("dataset", "identity"),
    )
    op.create_index("ix_automation_cases_dataset", "automation_cases", ["dataset"])
    op.create_index("ix_automation_cases_status", "automation_cases", ["status"])


def downgrade():
    if (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT EXISTS(SELECT 1 FROM automation_cases) OR EXISTS(SELECT 1 FROM company_targets)"
            )
        )
        .scalar()
    ):
        raise RuntimeError(
            "Automation source evidence and exclusions must be preserved"
        )
    op.drop_table("automation_cases")
    op.drop_table("company_targets")
