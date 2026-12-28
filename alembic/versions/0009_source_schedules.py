"""Persist administrator-controlled source schedules."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision = "0009_source_schedules"
down_revision = "0008_chat"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "source_configs",
        sa.Column(
            "schedule",
            pg.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )


def downgrade():
    op.drop_column("source_configs", "schedule")
