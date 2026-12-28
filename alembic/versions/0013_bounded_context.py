"""Bound legacy context excerpts; preserve raw files, chunk text, IDs and hashes."""

import json
from uuid import uuid4

import sqlalchemy as sa

from alembic import op

revision = "0013_bounded_context"
down_revision = "0012_scoped_checks"
branch_labels = depends_on = None


def upgrade():
    connection = op.get_bind()
    affected = list(
        connection.execute(
            sa.text(
                "SELECT DISTINCT dataset,bond_id FROM chunks WHERE char_length(parent_text)>2048 OR char_length(text)>2048"
            )
        )
    )
    connection.execute(
        sa.text("""UPDATE chunks SET parent_text=substring(parent_text FROM
       greatest(1,position(text IN parent_text)-greatest(0,(2048-char_length(text))/2)) FOR 2048)
       WHERE char_length(parent_text)>2048""")
    )
    for dataset, bond_id in affected:
        connection.execute(
            sa.text(
                "UPDATE bonds SET required_index_generation=required_index_generation+1 WHERE id=:id"
            ),
            {"id": bond_id},
        )
        connection.execute(
            sa.text("""INSERT INTO jobs (id,dataset,kind,dedupe_key,payload,result,status,stage,attempts,next_run_at,created_at,updated_at)
         VALUES (:id,:dataset,'reindex',:key,CAST(:payload AS jsonb),'{}'::jsonb,'queued','重建有界來源上下文',0,now(),now(),now()) ON CONFLICT (dataset,dedupe_key) DO NOTHING"""),
            {
                "id": uuid4(),
                "dataset": dataset,
                "key": "bounded-context-migration:" + str(bond_id),
                "payload": json.dumps({"bond_id": str(bond_id)}),
            },
        )


def downgrade():
    # Excerpts remain valid under the old schema; full source bytes are unchanged.
    pass
