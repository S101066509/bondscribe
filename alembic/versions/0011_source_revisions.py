"""Preserve independent sources and link revisions without deleting history."""

import hashlib
import json
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op


def digest(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


revision = "0011_source_revisions"
down_revision = "0010_source_policy"
branch_labels = depends_on = None


def upgrade():
    op.add_column(
        "source_documents", sa.Column("source_key", sa.String(64), nullable=True)
    )
    op.add_column(
        "source_documents",
        sa.Column("supersedes_id", pg.UUID(as_uuid=True), nullable=True),
    )
    connection = op.get_bind()
    rows = connection.execute(
        sa.text(
            "SELECT id,dataset,bond_id,title,source_url,revision FROM source_documents ORDER BY revision,created_at,id"
        )
    ).mappings()
    previous, counts = {}, {}
    for row in rows:
        key = (
            digest(["url", row["source_url"]])
            if row["source_url"]
            else digest(["title", row["title"]])
        )
        group = (row["dataset"], row["bond_id"], key)
        connection.execute(
            sa.text(
                "UPDATE source_documents SET source_key=:key,supersedes_id=:old WHERE id=:id"
            ),
            {"key": key, "old": previous.get(group), "id": row["id"]},
        )
        previous[group] = row["id"]
    op.alter_column("source_documents", "source_key", nullable=False)
    op.drop_constraint(
        "source_documents_dataset_bond_id_content_hash_key",
        "source_documents",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_source_revision",
        "source_documents",
        ["dataset", "bond_id", "source_key", "revision"],
    )
    op.create_foreign_key(
        "fk_source_supersedes",
        "source_documents",
        "source_documents",
        ["supersedes_id"],
        ["id"],
    )
    for dataset, bond_id, _ in previous:
        counts[(dataset, bond_id)] = counts.get((dataset, bond_id), 0) + 1
    # Old manifests included only the last file. Fail closed until a durable
    # reindex job has built the complete independent-source set.
    for (dataset, bond_id), count in counts.items():
        if count <= 1:
            continue
        connection.execute(
            sa.text(
                "UPDATE bonds SET required_index_generation=required_index_generation+1 WHERE id=:id"
            ),
            {"id": bond_id},
        )
        connection.execute(
            sa.text(
                "INSERT INTO jobs (id,dataset,kind,dedupe_key,payload,result,status,stage,attempts,next_run_at,created_at,updated_at) VALUES (:id,:dataset,'reindex',:key,CAST(:payload AS jsonb),'{}'::jsonb,'queued','重建完整來源索引',0,now(),now(),now()) ON CONFLICT (dataset,dedupe_key) DO NOTHING"
            ),
            {
                "id": uuid4(),
                "dataset": dataset,
                "key": "source-revision-migration:" + str(bond_id),
                "payload": '{"bond_id":"' + str(bond_id) + '"}',
            },
        )


def downgrade():
    connection = op.get_bind()
    if connection.execute(
        sa.text(
            "SELECT 1 FROM source_documents GROUP BY dataset,bond_id,content_hash HAVING count(*)>1 LIMIT 1"
        )
    ).scalar():
        raise RuntimeError(
            "Cannot downgrade independent source history into the old uniqueness constraint"
        )
    op.drop_constraint("fk_source_supersedes", "source_documents", type_="foreignkey")
    op.drop_constraint("uq_source_revision", "source_documents", type_="unique")
    op.create_unique_constraint(
        "source_documents_dataset_bond_id_content_hash_key",
        "source_documents",
        ["dataset", "bond_id", "content_hash"],
    )
    op.drop_column("source_documents", "supersedes_id")
    op.drop_column("source_documents", "source_key")
