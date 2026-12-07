"""Guards the two copies of ``materialize.py`` against drift.

gis-pipeline builds ``<id>.duckdb`` with its copy and vector-api opens it with
the SQL and table name of its own, so any difference in the build (escaping,
the CAST, the RTree index, ``MATERIALIZED_TABLE_NAME``) breaks the served
collection with every other test green. The copies may differ only in their
docstrings and logging: stdlib in vector-api, structlog in gis-pipeline.

Like ``test_private_tables_consistency.py``, it skips under
``make test-vector-api`` and runs for real through ``make test-repo-consistency``.
"""

import ast
from pathlib import Path

import pytest

REPO_ROOT: Path = Path(__file__).resolve().parent.parent.parent
DOCKER_COMPOSE_YML: Path = REPO_ROOT / "docker-compose.yml"
VECTOR_API_COPY: Path = REPO_ROOT / "vector-api" / "src" / "materialize.py"
GIS_PIPELINE_COPY: Path = (
    REPO_ROOT
    / "gis-pipeline"
    / "src"
    / "gis_pipeline"
    / "modules"
    / "db"
    / "materialize.py"
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(
        not DOCKER_COMPOSE_YML.is_file(),
        reason="needs the full repo; run through make test-repo-consistency",
    ),
]


class _DropDocstringsAndLogging(ast.NodeTransformer):
    """Remove function docstrings and every ``logger.<level>(...)`` statement."""

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        first = node.body[0] if node.body else None
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            node.body = node.body[1:]
        self.generic_visit(node)
        return node

    def visit_Expr(self, node: ast.Expr) -> ast.Expr | None:
        call = node.value
        if (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "logger"
        ):
            return None
        return node


def _module(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _table_name(module: ast.Module) -> object:
    for node in module.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "MATERIALIZED_TABLE_NAME"
            and isinstance(node.value, ast.Constant)
        ):
            return node.value.value
    raise AssertionError("MATERIALIZED_TABLE_NAME is not a module-level constant")


def _build_function(module: ast.Module) -> str:
    for node in module.body:
        if isinstance(node, ast.FunctionDef) and node.name == "materialize_collection":
            return ast.dump(_DropDocstringsAndLogging().visit(node))
    raise AssertionError("materialize_collection is not defined")


def test_both_copies_use_the_same_table_name() -> None:
    vector_api_name = _table_name(_module(VECTOR_API_COPY))
    gis_pipeline_name = _table_name(_module(GIS_PIPELINE_COPY))

    assert vector_api_name == gis_pipeline_name, (
        f"MATERIALIZED_TABLE_NAME differs: {vector_api_name!r} in {VECTOR_API_COPY}, "
        f"{gis_pipeline_name!r} in {GIS_PIPELINE_COPY}"
    )


def test_both_copies_build_the_same_table() -> None:
    assert _build_function(_module(VECTOR_API_COPY)) == _build_function(
        _module(GIS_PIPELINE_COPY)
    ), (
        f"materialize_collection differs between {VECTOR_API_COPY} and "
        f"{GIS_PIPELINE_COPY} beyond docstrings and logger calls; keep them identical"
    )
