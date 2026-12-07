"""Alembic migration environment.

The database URL is injected programmatically by
techpulse_collector.storage.upgrade_to_head(); nothing here reads os.environ.
"""

from alembic import context
from sqlalchemy import engine_from_config, pool

config = context.config

# DDL is handwritten in versions/; autogenerate is intentionally not used.
target_metadata = None


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


run_migrations_online()
