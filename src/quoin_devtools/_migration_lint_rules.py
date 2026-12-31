"""Rule definitions, waiver parsing, and violation detection for migration lint."""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections.abc import Iterator
from dataclasses import dataclass

from quoin_devtools._migration_lint_ast import (
    _call_arg,
    _inside_autocommit_block,
    _literal_str,
)

RULES: dict[str, str] = {
    "MIG001": (
        "op.drop_column is contract-stage only; remove the code path, ship a "
        "release, then drop the column in a later revision"
    ),
    "MIG002": (
        "op.drop_table is contract-stage only; old replicas may still read/write "
        "the table during a rolling deploy"
    ),
    "MIG003": (
        "op.drop_constraint is contract-stage only; old code may still rely on "
        "the constraint during a rolling deploy"
    ),
    "MIG004": (
        "column type change in op.alter_column is not expand/contract safe; add "
        "a new column, backfill, switch reads/writes, then drop the old one"
    ),
    "MIG005": (
        "in-place column rename (op.alter_column new_column_name) is forbidden; "
        "renames are add + backfill + switch + drop in a later release"
    ),
    "MIG006": (
        "in-place table rename (op.rename_table) is forbidden; create the new "
        "table, dual-write/backfill, switch, then drop the old one later"
    ),
    "MIG007": (
        "tightening a column to NOT NULL (op.alter_column nullable=False) is "
        "contract-stage only; old replicas may still write NULL"
    ),
    "MIG008": (
        "op.add_column with nullable=False and no server default breaks old "
        "replicas' inserts; add it nullable or with a server default, backfill, "
        "then tighten in a later release"
    ),
    "MIG009": (
        "op.create_index on a pre-existing table must pass "
        "postgresql_concurrently=True inside 'with op.get_context().autocommit_block():' "
        "so it does not block writes; tables created in the same revision are exempt"
    ),
}


_PRAGMA_MARKER = "migration-lint:"
_PRAGMA_RE = re.compile(r"#\s*migration-lint:\s*waive\s+([A-Z0-9]+)\s+--\s*(.*)$")
_PLACEHOLDER_REASONS = {"todo", "tbd", "fixme", "..."}
_EXEMPTIONS_FILENAME = "migration_lint_exemptions.toml"
_OP_ATTRS = {
    "drop_column",
    "drop_table",
    "drop_constraint",
    "alter_column",
    "rename_table",
    "add_column",
    "create_index",
    "create_table",
}


@dataclass(frozen=True)
class LintIssue:
    path: str
    line: int
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.code}: {self.message}"


@dataclass(frozen=True)
class _Waiver:
    line: int
    rule_id: str
    reason: str


def _collect_comments(source: str) -> dict[int, str]:
    comments: dict[int, str] = {}
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            comments[token.start[0]] = token.string
    return comments


def _parse_pragmas(
    comments: dict[int, str], filename: str
) -> tuple[dict[int, list[_Waiver]], list[LintIssue]]:
    waivers_by_line: dict[int, list[_Waiver]] = {}
    issues: list[LintIssue] = []
    for line_no, comment in sorted(comments.items()):
        if _PRAGMA_MARKER not in comment:
            continue
        if comment.count(_PRAGMA_MARKER) != 1:
            issues.append(
                LintIssue(
                    filename,
                    line_no,
                    "WAIVER",
                    "malformed waiver pragma: use one '# migration-lint: waive "
                    "MIG001 -- reason' per line",
                )
            )
            continue
        match = _PRAGMA_RE.match(comment.strip())
        if match is None:
            issues.append(
                LintIssue(
                    filename,
                    line_no,
                    "WAIVER",
                    "malformed waiver pragma (expected '# migration-lint: waive "
                    "MIG001 -- reason' with a non-blank reason)",
                )
            )
            continue
        rule_id, reason = match.group(1), match.group(2).strip()
        if rule_id not in RULES:
            issues.append(
                LintIssue(filename, line_no, "WAIVER", f"unknown waiver rule id {rule_id!r}")
            )
            continue
        if not reason or not any(char.isalnum() for char in reason):
            issues.append(
                LintIssue(
                    filename,
                    line_no,
                    "WAIVER",
                    f"waiver for {rule_id} requires a non-blank reason after '--'",
                )
            )
            continue
        if reason.lower() in _PLACEHOLDER_REASONS:
            issues.append(
                LintIssue(
                    filename,
                    line_no,
                    "WAIVER",
                    f"waiver for {rule_id} reason {reason!r} is a placeholder; explain why",
                )
            )
            continue
        waivers_by_line.setdefault(line_no, []).append(_Waiver(line_no, rule_id, reason))
    return waivers_by_line, issues


def _leading_comment_lines(
    stmt: ast.stmt, lines: list[str], comments: dict[int, str]
) -> Iterator[int]:
    line_no = stmt.lineno - 1
    while line_no >= 1 and line_no in comments and lines[line_no - 1].strip().startswith("#"):
        yield line_no
        line_no -= 1


def _call_violations(
    attr: str,
    call: ast.Call,
    *,
    is_batch: bool,
    batch_table: str | None,
    tables_created: set[str],
    parents: dict[ast.AST, ast.AST],
    op_names: set[str],
    alembic_names: set[str],
) -> list[tuple[str, str]]:
    """Return every rule violation for one op/batch call (possibly several).

    For ``op`` calls the table/column arguments are positional as in the
    Alembic API. For batch calls (``b.<op>(...)`` inside
    ``batch_alter_table``) the table is implicit from the context manager and
    the first positional argument is the column/constraint/index name.
    """
    violations: list[tuple[str, str]] = []
    label = "batch" if is_batch else "op"

    def table_arg() -> str:
        if is_batch:
            return batch_table or "?"
        return _literal_str(_call_arg(call, 0, ("table_name",))) or "?"

    if attr == "drop_column":
        table = table_arg()
        if is_batch:
            column = _literal_str(_call_arg(call, 0, ("column_name",))) or "?"
        else:
            column = _literal_str(_call_arg(call, 1, ("column_name",))) or "?"
        violations.append(("MIG001", f"{label}.drop_column on {table}.{column}"))
    elif attr == "drop_table":
        table = table_arg()
        violations.append(("MIG002", f"{label}.drop_table on {table}"))
    elif attr == "drop_constraint":
        name = _literal_str(_call_arg(call, 0, ("constraint_name",))) or "?"
        violations.append(("MIG003", f"{label}.drop_constraint on {name}"))
    elif attr == "rename_table":
        old = _literal_str(_call_arg(call, 0, ("old_table_name",))) or "?"
        new = _literal_str(_call_arg(call, 1, ("new_table_name",))) or "?"
        violations.append(("MIG006", f"{label}.rename_table {old} -> {new}"))
    elif attr == "alter_column":
        table = table_arg()
        if is_batch:
            column = _literal_str(_call_arg(call, 0, ("column_name",))) or "?"
        else:
            column = _literal_str(_call_arg(call, 1, ("column_name",))) or "?"
        keyword_names = {keyword.arg for keyword in call.keywords}
        if "new_column_name" in keyword_names:
            violations.append(("MIG005", f"{label}.alter_column rename of {table}.{column}"))
        if "type_" in keyword_names or "type" in keyword_names:
            violations.append(("MIG004", f"{label}.alter_column type change on {table}.{column}"))
        for keyword in call.keywords:
            if (
                keyword.arg == "nullable"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is False
            ):
                violations.append(
                    ("MIG007", f"{label}.alter_column sets {table}.{column} NOT NULL")
                )
    elif attr == "add_column":
        if is_batch:
            column_node = (
                call.args[0]
                if call.args
                else next((kw.value for kw in call.keywords if kw.arg == "column"), None)
            )
        elif call.args and len(call.args) >= 2:
            column_node = call.args[1]
        else:
            column_node = next((kw.value for kw in call.keywords if kw.arg == "column"), None)
        if isinstance(column_node, ast.Call):
            nullable = next(
                (kw.value for kw in column_node.keywords if kw.arg == "nullable"),
                None,
            )
            if isinstance(nullable, ast.Constant) and nullable.value is False:
                server_default = next(
                    (kw.value for kw in column_node.keywords if kw.arg == "server_default"),
                    None,
                )
                if server_default is None or (
                    isinstance(server_default, ast.Constant)
                    and server_default.value in (None, False)
                ):
                    table = table_arg()
                    violations.append(
                        ("MIG008", f"{label}.add_column NOT NULL without server_default on {table}")
                    )
    elif attr == "create_index":
        if is_batch:
            table_literal = batch_table
            index_name = _literal_str(_call_arg(call, 0, ("index_name",))) or "?"
        else:
            table_literal = _literal_str(_call_arg(call, 1, ("table_name",)))
            index_name = _literal_str(_call_arg(call, 0, ("index_name",))) or "?"
        if table_literal is not None and table_literal in tables_created:
            return violations
        concurrent = any(
            keyword.arg == "postgresql_concurrently"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value is True
            for keyword in call.keywords
        )
        if not (concurrent and _inside_autocommit_block(call, parents, op_names, alembic_names)):
            table_label = table_literal or "?"
            violations.append(
                (
                    "MIG009",
                    f"{label}.create_index {index_name} on pre-existing table {table_label} "
                    "without postgresql_concurrently=True in autocommit_block()",
                )
            )
    return violations
