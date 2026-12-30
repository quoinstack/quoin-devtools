"""Additional edge-case coverage for migration-lint analysis paths."""

from __future__ import annotations

from pathlib import Path

from quoin_devtools.migration_lint import LintIssue, lint_directory, lint_revision_source

_HEADER = """from __future__ import annotations

from alembic import op

revision = "0001"
down_revision = None
"""


def _write_revision(tmp_path: Path, body: str) -> Path:
    versions = tmp_path / "alembic" / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    path = versions / "0001_test_revision.py"
    path.write_text(_HEADER + "\n" + body, encoding="utf-8")
    return versions


def _lint(tmp_path: Path, body: str) -> list[LintIssue]:
    return lint_directory(_write_revision(tmp_path, body))


def _codes(issues: list[LintIssue]) -> list[str]:
    return [issue.code for issue in issues]


_GUARD_PREFIX = """
import sqlalchemy as sa


def _columns() -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {column["name"] for column in inspector.get_columns("t")}
"""


def test_keyword_call_args_and_missing_args(tmp_path: Path) -> None:
    issues = _lint(
        tmp_path,
        """
def upgrade() -> None:
    op.drop_column(table_name="agents", column_name="legacy")
    op.drop_table()
    op.create_index(index_name="ix", table_name="agents", columns=["legacy"])
""",
    )
    assert _codes(issues) == ["MIG001", "MIG002", "MIG009"]
    assert "agents.legacy" in issues[0].message
    assert "op.drop_table on ?" in issues[1].message


def test_import_alembic_alias_and_annotated_assign_alias(tmp_path: Path) -> None:
    issues = _lint(
        tmp_path,
        """
import alembic as al


def upgrade() -> None:
    al.op.drop_table("one")
    ops: object = op
    ops.drop_table("two")
""",
    )
    assert _codes(issues) == ["MIG002", "MIG002"]


def test_non_batch_with_contexts_and_autocommit_false_shapes(tmp_path: Path) -> None:
    issues = _lint(
        tmp_path,
        """
def upgrade() -> None:
    with not_a_call as b:
        b.drop_column("legacy")
    with other.batch_alter_table("agents") as c:
        c.drop_column("legacy")
    with something:
        op.create_index("ix1", "agents", ["col"], postgresql_concurrently=True)
    with wrapper():
        op.create_index("ix2", "agents", ["col"], postgresql_concurrently=True)
    with obj.autocommit_block:
        op.create_index("ix3", "agents", ["col"], postgresql_concurrently=True)
""",
    )
    assert _codes(issues) == ["MIG009", "MIG009", "MIG009"]


def test_sqlalchemy_inspect_alias_local_table_and_direct_columns(tmp_path: Path) -> None:
    issues = _lint(
        tmp_path,
        """
from sqlalchemy import inspect as sa_inspect


def upgrade() -> None:
    table = "t"
    inspector = sa_inspect(op.get_bind())
    existing = {column["name"] for column in inspector.get_columns(table)}
    if "col_a" in existing:
        op.drop_column(table, "col_a")
    direct = inspector.get_columns("t")
    if "col_b" in direct:
        op.drop_column("t", "col_b")
""",
    )
    assert issues == []


def test_helper_keyword_argument_missing_argument_and_annotation(tmp_path: Path) -> None:
    issues = _lint(
        tmp_path,
        """
import sqlalchemy as sa


def _existing_columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {column["name"] for column in inspector.get_columns(table)}


def upgrade() -> None:
    existing: set[str] = _existing_columns(table="t")
    if "col" in existing:
        op.drop_column("t", "col")
    missing = _existing_columns()
    if "other" in missing:
        op.drop_column("t", "other")
""",
    )
    assert issues == []


def test_analyze_function_while_try_nested_definitions(tmp_path: Path) -> None:
    issues = _lint(
        tmp_path,
        _GUARD_PREFIX
        + """
def upgrade() -> None:
    existing: set[str] = _columns()
    while False:
        existing = set()
    try:
        pass
    except Exception:
        pass
    else:
        pass
    finally:
        pass

    def nested() -> None:
        pass

    class Nested:
        pass

    if "col" in existing:
        op.drop_column("t", "col")
""",
    )
    assert _codes(issues) == ["MIG001"]


def test_boolean_guard_shapes_and_dynamic_values(tmp_path: Path) -> None:
    issues = _lint(
        tmp_path,
        _GUARD_PREFIX
        + """
def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing = {column["name"] for column in inspector.get_columns("t")}
    if existing is not None and "a" in existing:
        op.drop_column("t", "a")
    if not ("b" not in existing):
        op.drop_column("t", "b")
    if "c" not in existing:
        return
    op.drop_column("t", "c")
""",
    )
    assert issues == []


def test_boolean_and_early_exit_and_else_absence_guards(tmp_path: Path) -> None:
    issues = _lint(
        tmp_path,
        _GUARD_PREFIX
        + """
def upgrade() -> None:
    existing = _columns()
    other = _columns()
    if "b" not in existing and "b" not in other:
        return
    op.drop_column("t", "b")
""",
    )
    assert issues == []

    issues = _lint(
        tmp_path,
        _GUARD_PREFIX
        + """
def upgrade() -> None:
    existing = _columns()
    if not ("b" in existing):
        return
    op.drop_column("t", "b")
""",
    )
    assert issues == []


def test_else_branch_of_absence_guard_and_or_polarity(tmp_path: Path) -> None:
    issues = _lint(
        tmp_path,
        _GUARD_PREFIX
        + """
def upgrade() -> None:
    existing = _columns()
    if "c" not in existing:
        pass
    else:
        op.drop_column("t", "c")
""",
    )
    assert issues == []

    issues = _lint(
        tmp_path,
        _GUARD_PREFIX
        + """
def upgrade() -> None:
    existing = _columns()
    if "a" in existing or "b" in existing:
        op.drop_column("t", "a")
""",
    )
    assert _codes(issues) == ["MIG001"]


def test_dynamic_column_and_dynamic_table_guards(tmp_path: Path) -> None:
    issues = _lint(
        tmp_path,
        _GUARD_PREFIX
        + """
def _name() -> str:
    return "col"


def upgrade() -> None:
    op.drop_column("t", _name())
    table = _name()
    inspector = sa.inspect(op.get_bind())
    existing = {column["name"] for column in inspector.get_columns(table)}
    if "col" in existing:
        op.drop_column("t", "col")
""",
    )
    assert _codes(issues) == ["MIG001"]


def test_waiver_plain_comment_malformed_placeholder_and_orphan(tmp_path: Path) -> None:
    assert (
        _lint(
            tmp_path,
            """
import sqlalchemy as sa


def upgrade() -> None:
    # ordinary comment, not a waiver
    op.add_column("agents", sa.Column("note", sa.String(length=10), nullable=True))
""",
        )
        == []
    )
    issues = _lint(
        tmp_path,
        """
def upgrade() -> None:
    # migration-lint: waive MIG001 -- first # migration-lint: waive MIG001 -- second
    op.drop_column("agents", "legacy")
""",
    )
    assert _codes(issues) == ["WAIVER", "MIG001"]
    assert "malformed waiver pragma" in issues[0].message

    issues = _lint(
        tmp_path,
        """
def upgrade() -> None:
    # migration-lint: waive MIG001 -- TBD
    op.drop_column("agents", "legacy")
""",
    )
    assert _codes(issues) == ["WAIVER", "MIG001"]
    assert "placeholder" in issues[0].message

    issues = _lint(
        tmp_path,
        """
def upgrade() -> None:
    pass
# migration-lint: waive MIG001 -- orphan waiver after all statements
""",
    )
    assert _codes(issues) == ["WAIVER"]
    assert "not adjacent" in issues[0].message


def test_keyword_column_add_column_and_helper_recursion_and_init_skip(
    tmp_path: Path,
) -> None:
    issues = _lint(
        tmp_path,
        """
import sqlalchemy as sa


def upgrade() -> None:
    op.add_column("agents", column=sa.Column("req", sa.String(length=10), nullable=False))
""",
    )
    assert _codes(issues) == ["MIG008"]

    issues = _lint(
        tmp_path,
        """
def _drop() -> None:
    op.drop_table("legacy")


def upgrade() -> None:
    _drop()
    _drop()
""",
    )
    assert _codes(issues) == ["MIG002"]

    versions = _write_revision(
        tmp_path / "skip",
        """
def upgrade() -> None:
    pass
""",
    )
    (versions / "__init__.py").write_text("def broken(:\n", encoding="utf-8")
    assert lint_directory(versions) == []


def test_operator_precedence_and_inline_comment_comments(tmp_path: Path) -> None:
    source = (
        "from alembic import op\n\n"
        "def upgrade() -> None:\n"
        "    # migration-lint: waive MIG002 -- intentional\n"
        "    op.drop_table('x')  # trailing ordinary comment\n"
    )
    assert lint_revision_source(source) == []
