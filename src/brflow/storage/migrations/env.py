from alembic import context
from sqlalchemy import engine_from_config

from brflow.storage.tables import metadata

config = context.config
target_metadata = metadata


def run_migrations_online():
    engine = config.attributes.get("engine")
    if engine is None:
        engine = engine_from_config(config.get_section(config.config_ini_section))
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


run_migrations_online()
