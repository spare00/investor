"""Alembic's default version_num is VARCHAR(32); revisions must fit it."""

import ast
from pathlib import Path


def test_revision_ids_fit_default_alembic_version_column() -> None:
    root = Path(__file__).resolve().parents[2] / "migrations" / "versions"
    for path in root.glob("*.py"):
        for statement in ast.parse(path.read_text()).body:
            if isinstance(statement, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "revision"
                for target in statement.targets
            ):
                value = ast.literal_eval(statement.value)
                assert isinstance(value, str) and len(value) <= 32, path.name


def test_pending_evidence_migrations_upgrade_and_downgrade() -> None:
    import importlib.util

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect

    root = Path(__file__).resolve().parents[2] / "migrations" / "versions"
    modules = []
    for filename in ("0015_account_currency_balance_snapshots.py", "0016_accounting_evidence.py"):
        spec = importlib.util.spec_from_file_location(filename[:-3], root / filename)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        modules.append(module)
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            for module in modules:
                module.upgrade()
            assert "accounting_evidence" in inspect(connection).get_table_names()
            assert "account_currency_balance_snapshots" in inspect(connection).get_table_names()
            for module in reversed(modules):
                module.downgrade()
            assert inspect(connection).get_table_names() == []
    engine.dispose()
