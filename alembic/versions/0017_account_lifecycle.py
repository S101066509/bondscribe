"""Temporary provisioned credentials require a first password change.

Existing credentials were operator configured; preserve them without inventing
an initial-password status. No credential or historical session is rewritten.
"""

import sqlalchemy as sa

from alembic import op

revision = "0017_account_lifecycle"
down_revision = "0016_source_policy"
branch_labels = depends_on = None


def upgrade():
    op.add_column(
        "users",
        sa.Column(
            "must_change_password",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade():
    op.drop_column("users", "must_change_password")
