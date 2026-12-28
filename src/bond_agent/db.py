"""Short application migrations followed by the official checkpoint setup."""

import psycopg
from alembic.config import Config
from langgraph.checkpoint.postgres import PostgresSaver
from sqlalchemy import create_engine

from alembic import command
from bond_agent.settings import PROJECT_ROOT, DatabaseSettings

CHECKPOINT_TABLES = frozenset(
    {
        "checkpoint_migrations",
        "checkpoints",
        "checkpoint_blobs",
        "checkpoint_writes",
    }
)


def include_application_object(obj, name, type_, reflected, compare_to):
    """Do not let application autogenerate manage LangGraph-owned tables/indexes."""
    if type_ == "table":
        return name not in CHECKPOINT_TABLES
    table = getattr(obj, "table", None)
    return table is None or table.name not in CHECKPOINT_TABLES


def make_engine(settings: DatabaseSettings):
    return create_engine(settings.sqlalchemy_url, pool_pre_ping=True)


def initialize_database(settings: DatabaseSettings | None = None) -> dict:
    settings = settings or DatabaseSettings()
    engine = make_engine(settings)
    try:
        config = Config(str(PROJECT_ROOT / "alembic.ini"))
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
    finally:
        engine.dispose()
    # Setup owns its own autocommit connection; these are not application migrations.
    with PostgresSaver.from_conn_string(settings.psycopg_dsn) as saver:
        saver.setup()
    with psycopg.connect(settings.psycopg_dsn) as connection:
        extensions = dict(
            connection.execute(
                "SELECT extname, extversion FROM pg_extension WHERE extname IN ('vector', 'pg_trgm')"
            ).fetchall()
        )
        revision = connection.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone()[0]
        server = connection.execute("SHOW server_version").fetchone()[0]
    return {
        "project_version": (PROJECT_ROOT / "VERSION").read_text().strip(),
        "server_version": server,
        "extensions": extensions,
        "alembic_revision": revision,
        "checkpoint_setup": "ready",
    }
