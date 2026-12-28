"""Persist manual applicability decisions across upstream source revisions."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision = "0016_source_policy"
down_revision = "0015_source_lifecycle"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "source_policies",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("dataset", sa.String(8), nullable=False),
        sa.Column(
            "bond_id", pg.UUID(as_uuid=True), sa.ForeignKey("bonds.id"), nullable=False
        ),
        sa.Column("source_key", sa.String(64), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column(
            "replacement_id",
            pg.UUID(as_uuid=True),
            sa.ForeignKey("source_documents.id"),
            nullable=True,
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(2000), nullable=False),
        sa.Column("actor_id", sa.String(80), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("dataset", "bond_id", "source_key"),
    )
    op.execute("""
        INSERT INTO source_policies(id,dataset,bond_id,source_key,state,replacement_id,revision,reason,updated_at)
        SELECT gen_random_uuid(),d.dataset,d.bond_id,d.source_key,
          CASE WHEN d.lifecycle IN ('withdrawn','replaced') THEN d.lifecycle
               WHEN d.lifecycle='quarantined' AND (d.parse_error='{}'::jsonb OR EXISTS(SELECT 1 FROM audit_events a WHERE a.dataset=d.dataset AND a.subject=d.id::text AND a.action='source_quarantine')) THEN 'quarantined'
               ELSE 'active' END,
          CASE WHEN d.lifecycle='replaced' THEN d.replacement_id ELSE NULL END,
          1,'Migrated existing applicability without changing evidence',now()
        FROM (SELECT DISTINCT ON(dataset,bond_id,source_key) * FROM source_documents ORDER BY dataset,bond_id,source_key,revision DESC) d
    """)


def downgrade():
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM source_policies WHERE state<>'active' LIMIT 1"))
        .scalar()
    ):
        raise RuntimeError("Back up explicit logical source policies before downgrade")
    op.drop_table("source_policies")
