"""Add automatic publication authorities without changing human decisions or history."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision = "0019_automatic_publication"
down_revision = "0018_legacy_source_policy"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "auto_publications",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "document_id",
            sa.Uuid(),
            sa.ForeignKey("generated_documents.id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("jobs.id"), nullable=False),
        sa.Column("dataset", sa.String(8), nullable=False),
        sa.Column("manifest_hash", sa.String(64), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("model_config_hash", sa.String(64), nullable=False),
        sa.Column("validator_version", sa.String(80), nullable=False),
        sa.Column("policy_version", sa.String(80), nullable=False),
        sa.Column("artifact_refs", pg.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("applied_at", sa.DateTime(timezone=True)),
    )


def downgrade():
    # Once used, this table is publication history and cannot silently be discarded.
    if (
        op.get_bind()
        .execute(sa.text("SELECT EXISTS(SELECT 1 FROM auto_publications)"))
        .scalar()
    ):
        raise RuntimeError(
            "Automatic publication history must be preserved before downgrade"
        )
    op.drop_table("auto_publications")
