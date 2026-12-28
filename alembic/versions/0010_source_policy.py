"""Persist the shared source update budget across workers and restarts."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision = "0010_source_policy"
down_revision = "0009_source_schedules"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "source_configs",
        sa.Column(
            "request_state",
            pg.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )


def downgrade():
    op.drop_column("source_configs", "request_state")
