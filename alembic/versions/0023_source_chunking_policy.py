"""Persist explicitly selected bounded packing without changing old identities."""

import sqlalchemy as sa

from alembic import op

revision = "0023_source_chunking_policy"
down_revision = "0022_conversation_state"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("source_documents", sa.Column("chunking_policy", sa.String(80)))


def downgrade():
    op.drop_column("source_documents", "chunking_policy")
