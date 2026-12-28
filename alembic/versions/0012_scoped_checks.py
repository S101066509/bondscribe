"""Conservative check timestamps: never infer all freshness from a market check."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision = "0012_scoped_checks"
down_revision = "0011_source_revisions"
branch_labels = depends_on = None


def upgrade():
    op.add_column(
        "bonds",
        sa.Column(
            "checked_at_by_group",
            pg.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.add_column(
        "issuers",
        sa.Column("rating_checked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "source_documents",
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
    )
    connection = op.get_bind()
    # Only a matching persisted raw provenance proves a historical group check.
    for group in ["terms", "issue_rating", "market"]:
        connection.execute(
            sa.text("""UPDATE bonds b SET checked_at_by_group = checked_at_by_group || jsonb_build_object(:group, LEAST(b.last_checked_at,r.fetched_at))
            FROM raw_records r WHERE b.last_checked_at IS NOT NULL AND r.dataset=b.dataset AND r.id::text=b.provenance->:group->>'raw_record_id'"""),
            {"group": group},
        )
    connection.execute(
        sa.text("""UPDATE issuers i SET rating_checked_at=(SELECT LEAST(f.observed_at,r.fetched_at)
       FROM fact_snapshots f JOIN raw_records r ON r.id=f.raw_record_id
       WHERE f.dataset=i.dataset AND f.subject_id=i.id AND f.group_name='issuer_rating' AND f.revision=i.rating_revision
       AND f.content=i.rating ORDER BY f.sequence DESC,f.observed_at DESC LIMIT 1)""")
    )
    connection.execute(
        sa.text("""UPDATE source_documents d SET checked_at=LEAST(d.created_at,r.fetched_at)
       FROM raw_records r WHERE r.id=d.raw_record_id AND r.dataset=d.dataset""")
    )


def downgrade():
    op.drop_column("source_documents", "checked_at")
    op.drop_column("issuers", "rating_checked_at")
    op.drop_column("bonds", "checked_at_by_group")
