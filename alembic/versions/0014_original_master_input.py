"""Preserve input provenance; never reconstruct lost legacy decimal precision."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision = "0014_original_master_input"
down_revision = "0013_bounded_context"
branch_labels = depends_on = None


def upgrade():
    op.add_column(
        "raw_records",
        sa.Column(
            "evidence_kind",
            sa.String(40),
            nullable=False,
            server_default="source_bytes",
        ),
    )
    op.add_column(
        "raw_records",
        sa.Column("input_raw_record_id", pg.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "raw_records", sa.Column("input_record_index", sa.Integer(), nullable=True)
    )
    op.create_foreign_key(
        "fk_raw_original_input",
        "raw_records",
        "raw_records",
        ["input_raw_record_id"],
        ["id"],
    )
    connection = op.get_bind()
    connection.execute(
        sa.text(
            "UPDATE raw_records SET evidence_kind='legacy_normalized' WHERE source IN ('fixture','import') AND media_type='application/json'"
        )
    )
    for constraint in sa.inspect(connection).get_unique_constraints("fact_snapshots"):
        if set(constraint["column_names"]) == {
            "dataset",
            "subject_id",
            "group_name",
            "content_hash",
            "sequence",
        }:
            op.drop_constraint(constraint["name"], "fact_snapshots", type_="unique")
    op.create_unique_constraint(
        "uq_fact_observation_raw",
        "fact_snapshots",
        ["dataset", "subject_id", "group_name", "raw_record_id"],
    )


def downgrade():
    connection = op.get_bind()
    if (
        connection.execute(
            sa.text(
                "SELECT 1 FROM raw_records WHERE input_raw_record_id IS NOT NULL LIMIT 1"
            )
        ).scalar()
        or connection.execute(
            sa.text(
                "SELECT 1 FROM fact_snapshots GROUP BY dataset,subject_id,group_name,content_hash,sequence HAVING count(*)>1 LIMIT 1"
            )
        ).scalar()
    ):
        raise RuntimeError(
            "Cannot downgrade original-file mappings or multiple observation evidence without a backup"
        )
    op.drop_constraint("uq_fact_observation_raw", "fact_snapshots", type_="unique")
    op.create_unique_constraint(
        "uq_fact_legacy",
        "fact_snapshots",
        ["dataset", "subject_id", "group_name", "content_hash", "sequence"],
    )
    op.drop_constraint("fk_raw_original_input", "raw_records", type_="foreignkey")
    for column in ["input_record_index", "input_raw_record_id", "evidence_kind"]:
        op.drop_column("raw_records", column)
