"""Add reversible archive and private history deletion tombstones."""

import sqlalchemy as sa

from alembic import op

revision = "0022_conversation_state"
down_revision = "0021_report_search"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("conversations", sa.Column("archived_at", sa.DateTime(timezone=True)))
    op.add_column("conversations", sa.Column("deleted_at", sa.DateTime(timezone=True)))
    op.create_index(
        "ix_conversations_owner_state",
        "conversations",
        ["dataset", "actor_id", "deleted_at", "archived_at"],
    )


def downgrade():
    op.drop_index("ix_conversations_owner_state", table_name="conversations")
    op.drop_column("conversations", "deleted_at")
    op.drop_column("conversations", "archived_at")
