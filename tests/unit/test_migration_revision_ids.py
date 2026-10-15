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
