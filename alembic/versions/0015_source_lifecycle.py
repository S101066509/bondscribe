"""Keep rejected raw evidence separate from applicable index sources."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision = "0015_source_lifecycle"
down_revision = "0014_original_master_input"
branch_labels = depends_on = None


def upgrade():
    op.add_column(
        "source_documents",
        sa.Column("lifecycle", sa.String(32), nullable=False, server_default="active"),
    )
    op.add_column(
        "source_documents",
        sa.Column("required", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "source_documents",
        sa.Column("parse_error", pg.JSONB(), nullable=False, server_default="{}"),
    )
    op.add_column(
        "source_documents",
        sa.Column("replacement_id", pg.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_source_replacement",
        "source_documents",
        "source_documents",
        ["replacement_id"],
        ["id"],
    )
    # No existing mapping proves optionality. Conservatively retain every legacy
    # source as necessary; retain all raw/chunks/manifests and require explicit admin mapping.
    op.execute("UPDATE source_documents SET required=true")
    op.create_table(
        "source_operations",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("dataset", sa.String(8), nullable=False),
        sa.Column("request_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("result", pg.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("dataset", "request_id"),
    )


def downgrade():
    if (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT 1 FROM source_documents WHERE lifecycle <> 'active' LIMIT 1"
            )
        )
        .scalar()
        or op.get_bind()
        .execute(sa.text("SELECT 1 FROM source_operations LIMIT 1"))
        .scalar()
    ):
        raise RuntimeError("Source lifecycle decisions require backup before downgrade")
    op.drop_table("source_operations")
    op.drop_constraint("fk_source_replacement", "source_documents", type_="foreignkey")
    for column in ["replacement_id", "parse_error", "required", "lifecycle"]:
        op.drop_column("source_documents", column)
