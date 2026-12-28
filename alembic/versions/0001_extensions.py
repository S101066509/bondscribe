"""Enable the shared PostgreSQL extensions required by the POC."""

from alembic import op

revision = "0001_extensions"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")


def downgrade():
    # Shared extensions may be used by domain/checkpoint data; never drop implicitly.
    pass
