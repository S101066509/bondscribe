"""Recover accepted legacy manual policies even after pre-fix sync resurrection."""

import json

import sqlalchemy as sa

from alembic import op

revision = "0018_legacy_source_policy"
down_revision = "0017_account_lifecycle"
branch_labels = depends_on = None


def upgrade():
    connection = op.get_bind()
    rows = (
        connection.execute(
            sa.text("""
      SELECT p.id AS policy_id,p.dataset,p.bond_id,d.id AS document_id,d.lifecycle,
             a.id AS audit_id,a.actor_id,a.detail,a.action,r.id AS replacement_id
      FROM source_policies p
      JOIN LATERAL (SELECT * FROM source_documents WHERE dataset=p.dataset AND bond_id=p.bond_id AND source_key=p.source_key ORDER BY revision DESC LIMIT 1) d ON true
      JOIN LATERAL (SELECT a.* FROM audit_events a JOIN source_documents old ON old.id::text=a.subject AND old.dataset=a.dataset
        WHERE a.dataset=p.dataset AND old.bond_id=p.bond_id AND old.source_key=p.source_key
        AND a.action IN ('source_activate','source_quarantine','source_withdraw','source_replace_with') ORDER BY a.created_at DESC,a.id DESC LIMIT 1) a ON true
      LEFT JOIN source_documents r ON r.id::text=a.detail->>'replacement_id' AND r.dataset=p.dataset AND r.bond_id=p.bond_id
      WHERE p.actor_id IS NULL AND p.revision=1 AND p.reason='Migrated existing applicability without changing evidence'
    """)
        )
        .mappings()
        .all()
    )
    for row in rows:
        state = {
            "source_activate": "active",
            "source_quarantine": "quarantined",
            "source_withdraw": "withdrawn",
            "source_replace_with": "replaced",
        }[row["action"]]
        replacement = row["replacement_id"] if state == "replaced" else None
        if state == "replaced" and replacement is None:
            state = "quarantined"
        params = {
            **row,
            "state": state,
            "replacement_id": replacement,
            "reason": str(
                row["detail"].get("reason") or "Recovered accepted legacy manual policy"
            )[:2000],
        }
        connection.execute(
            sa.text(
                "UPDATE source_policies SET state=:state,replacement_id=:replacement_id,reason=:reason,actor_id=:actor_id,revision=2,updated_at=now() WHERE id=:policy_id"
            ),
            params,
        )
        # An old activation must not clear a newer automatic parser failure.
        if state != "active" and row["lifecycle"] != state:
            connection.execute(
                sa.text(
                    "UPDATE source_documents SET lifecycle=:state,replacement_id=:replacement_id,checked_at=NULL WHERE id=:document_id"
                ),
                params,
            )
            connection.execute(
                sa.text(
                    "UPDATE bonds SET required_index_generation=required_index_generation+1 WHERE id=:bond_id"
                ),
                params,
            )
        connection.execute(
            sa.text(
                "INSERT INTO audit_events(id,dataset,actor_id,action,subject,detail,created_at) VALUES(gen_random_uuid(),:dataset,:actor_id,'source_policy_recovered',:subject,CAST(:detail AS jsonb),now())"
            ),
            {
                **params,
                "subject": str(row["document_id"]),
                "detail": json.dumps(
                    {
                        "original_audit_id": str(row["audit_id"]),
                        "state": state,
                        "evidence_preserved": True,
                    }
                ),
            },
        )


def downgrade():
    # Recovered accepted decisions are durable data, not reverted by schema rollback.
    pass
