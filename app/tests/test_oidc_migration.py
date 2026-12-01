from alembic import command
from sqlalchemy import create_engine, inspect

from plainboard.db_move import alembic_config


def test_oidc_migration_round_trip(tmp_path):
    url = f"sqlite:///{tmp_path / 'oidc.db'}"
    config = alembic_config(url)
    command.upgrade(config, "head")
    engine = create_engine(url)
    tables = {"oidc_identities", "oidc_transactions", "oidc_sessions"}
    assert tables <= set(inspect(engine).get_table_names())
    command.downgrade(config, "0106")
    assert not tables.intersection(inspect(engine).get_table_names())
    command.upgrade(config, "head")
    assert tables <= set(inspect(engine).get_table_names())
    engine.dispose()
