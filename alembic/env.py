"""Alembic environment. Schema comes from the SQLAlchemy models."""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from kiln.config import Settings
from kiln.db import install_triggers
from kiln.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _url() -> str:
    override = config.get_main_option("sqlalchemy.url")
    x_args = context.get_x_argument(as_dictionary=True)
    if x_args.get("url"):
        return x_args["url"]
    env_url = Settings().database_url
    if env_url:
        return env_url
    return override or "sqlite:///./data/kiln.db"


def run_migrations_offline() -> None:
    context.configure(url=_url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    configuration = config.get_section(config.config_ini_section) or {}
    configuration["sqlalchemy.url"] = _url()
    connectable = engine_from_config(configuration, prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()


def apply_schema(connection) -> None:
    Base.metadata.create_all(bind=connection)
    install_triggers(connection)
