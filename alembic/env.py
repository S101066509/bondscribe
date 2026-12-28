from logging.config import fileConfig

from alembic import context
from bond_agent.db import include_application_object, make_engine
from bond_agent.settings import DatabaseSettings

config = context.config
if config.config_file_name:
    fileConfig(config.config_file_name)
from bond_agent.models import Base

target_metadata = Base.metadata


def run_on_connection(connection):
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_object=include_application_object,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    context.configure(
        url=DatabaseSettings().sqlalchemy_url,
        target_metadata=target_metadata,
        literal_binds=True,
        include_object=include_application_object,
    )
    with context.begin_transaction():
        context.run_migrations()
elif config.attributes.get("connection") is not None:
    run_on_connection(config.attributes["connection"])
else:
    engine = make_engine(DatabaseSettings())
    try:
        with engine.connect() as connection:
            run_on_connection(connection)
    finally:
        engine.dispose()
