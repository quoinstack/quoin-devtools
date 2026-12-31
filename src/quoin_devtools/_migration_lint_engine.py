"""Engine and CLI for migration lint."""

from __future__ import annotations

import argparse
import ast
import sys
import tokenize
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from quoin_devtools._migration_lint_ast import (
    _analyze_function,
    _build_parents,
    _call_arg,
    _classify_call,
    _enclosing_stmt,
    _GuardContext,
    _is_existence_guarded_drop,
    _literal_str,
    _module_string_globals,
    _qualifying_helper_returns,
    _resolve_op_names,
    _sqlalchemy_import_names,
)
from quoin_devtools._migration_lint_exemptions import _load_exemptions
from quoin_devtools._migration_lint_rules import (
    _EXEMPTIONS_FILENAME,
    _OP_ATTRS,
    RULES,
    LintIssue,
    _call_violations,
    _collect_comments,
    _leading_comment_lines,
    _parse_pragmas,
    _Waiver,
)


@dataclass(frozen=True)
class MigrationLintConfig:
    """Repo-owned paths and waiver registry location for the lint."""

    repo_root: Path = Path(".")
    versions_dir: Path | None = None
    exemptions_path: Path | None = None
    exemptions_filename: str = _EXEMPTIONS_FILENAME

    @property
    def resolved_versions_dir(self) -> Path:
        """The versions directory: override resolved against repo_root, or default."""
        if self.versions_dir is not None:
            return _resolve_against_repo(self.repo_root, self.versions_dir)
        return Path(self.repo_root) / "alembic" / "versions"

    @property
    def resolved_exemptions_path(self) -> Path | None:
        """Explicit exemption registry resolved against repo_root, if supplied."""
        if self.exemptions_path is None:
            return None
        return _resolve_against_repo(self.repo_root, self.exemptions_path)


def _resolve_against_repo(repo_root: Path, path: Path) -> Path:
    candidate = Path(path)
    return candidate if candidate.is_absolute() else Path(repo_root) / candidate


def lint_revision_source(source: str, filename: str = "<revision>") -> list[LintIssue]:
    try:
        tree = ast.parse(source, filename)
    except SyntaxError as exc:
        return [LintIssue(filename, exc.lineno or 1, "SYNTAX", f"could not parse revision: {exc}")]

    try:
        from quoin_devtools import migration_lint as _facade

        _collect = getattr(_facade, "_collect_comments", _collect_comments)
        comments = _collect(source)
    except tokenize.TokenError as exc:
        return [LintIssue(filename, 1, "SYNTAX", f"could not tokenize revision: {exc}")]
    lines = source.splitlines()

    module_functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    upgrade = module_functions.get("upgrade")
    if upgrade is None:
        return [LintIssue(filename, 1, "MIG000", "revision defines no upgrade() function")]

    # Collect op calls from upgrade() and local helper functions it calls.
    calls: list[ast.Call] = []
    seen_call_ids: set[int] = set()
    visited_functions: set[str] = set()

    def scan_function(function: ast.FunctionDef) -> None:
        if function.name in visited_functions:
            return
        visited_functions.add(function.name)
        for node in ast.walk(function):
            if not isinstance(node, ast.Call):
                continue
            if id(node) not in seen_call_ids:
                seen_call_ids.add(id(node))
                calls.append(node)
            if isinstance(node.func, ast.Name) and node.func.id in module_functions:
                scan_function(module_functions[node.func.id])

    scan_function(upgrade)
    calls.sort(key=lambda call: (call.lineno, call.col_offset))

    parents = _build_parents(tree)
    op_names, alembic_names = _resolve_op_names(tree)
    sa_module_names, sa_inspect_names = _sqlalchemy_import_names(tree)
    guard_globals = _module_string_globals(tree)
    guard_ctx = _GuardContext(
        module_names=sa_module_names,
        inspect_names=sa_inspect_names,
        helper_returns=_qualifying_helper_returns(
            module_functions, sa_module_names, sa_inspect_names, guard_globals
        ),
        globals_map=guard_globals,
    )
    guard_analyses = {
        name: _analyze_function(func, guard_ctx) for name, func in module_functions.items()
    }
    tables_created: set[str] = set()
    for call in calls:
        attr, batch_table = _classify_call(call, parents, op_names, alembic_names)
        if attr == "create_table" and batch_table is None:
            table = _literal_str(_call_arg(call, 0, ("table_name", "name")))
            if table is not None:
                tables_created.add(table)

    waivers_by_line, issues = _parse_pragmas(comments, filename)

    statement_of: dict[int, ast.stmt] = {}
    statement_spans: list[tuple[ast.stmt, int, int]] = []
    for call in calls:
        stmt = _enclosing_stmt(call, parents)
        if stmt is not None and id(stmt) not in statement_of:
            statement_of[id(stmt)] = stmt
            statement_spans.append((stmt, stmt.lineno, stmt.end_lineno or stmt.lineno))

    def statement_for_waiver(line_no: int) -> ast.stmt | None:
        # A pure comment line attaches to the closest following statement whose
        # leading comment block contains it. This matters for ops nested in a
        # ``with`` block (batch_alter_table / autocommit_block), whose enclosing
        # With span also contains the waiver line but is not the op statement.
        if lines[line_no - 1].strip().startswith("#"):
            candidates = [
                stmt
                for stmt, _start, _end in statement_spans
                if line_no in set(_leading_comment_lines(stmt, lines, comments))
            ]
            if candidates:
                return min(candidates, key=lambda stmt: stmt.lineno)
        best: ast.stmt | None = None
        best_width = sys.maxsize
        for stmt, start, end in statement_spans:
            if start <= line_no <= end:
                width = end - start
                if width < best_width:
                    best = stmt
                    best_width = width
        if best is not None:
            return best
        for stmt, _start, _end in statement_spans:
            if line_no in set(_leading_comment_lines(stmt, lines, comments)):
                return stmt
        return None

    waivers: list[tuple[_Waiver, ast.stmt | None]] = []
    for line_no in sorted(waivers_by_line):
        for waiver in waivers_by_line[line_no]:
            waivers.append((waiver, statement_for_waiver(line_no)))

    used_waiver_ids: set[int] = set()
    for call in calls:
        attr, batch_table = _classify_call(call, parents, op_names, alembic_names)
        if attr not in _OP_ATTRS:
            continue
        violations = _call_violations(
            attr,
            call,
            is_batch=batch_table is not None,
            batch_table=batch_table,
            tables_created=tables_created,
            parents=parents,
            op_names=op_names,
            alembic_names=alembic_names,
        )
        stmt = _enclosing_stmt(call, parents)
        if (
            attr == "drop_column"
            and batch_table is None
            and _is_existence_guarded_drop(call, parents, guard_analyses, guard_ctx)
        ):
            violations = [v for v in violations if v[0] != "MIG001"]
        for rule_id, message in violations:
            matched_waiver: _Waiver | None = None
            if stmt is not None:
                for waiver, attached_stmt in waivers:
                    if id(waiver) in used_waiver_ids:
                        continue
                    if attached_stmt is stmt and waiver.rule_id == rule_id:
                        matched_waiver = waiver
                        break
            if matched_waiver is not None:
                used_waiver_ids.add(id(matched_waiver))
                continue
            rationale = RULES[rule_id]
            issues.append(LintIssue(filename, call.lineno, rule_id, f"{message} ({rationale})"))

    for waiver, attached_stmt in waivers:
        if id(waiver) in used_waiver_ids:
            continue
        location = (
            "does not match a flagged statement it is attached to"
            if attached_stmt is not None
            else "is not adjacent to a checked operation statement"
        )
        issues.append(
            LintIssue(
                filename,
                waiver.line,
                "WAIVER",
                f"stale/unused waiver for {waiver.rule_id}: {location}",
            )
        )

    issues.sort(key=lambda issue: (issue.line, issue.code))
    return issues


def lint_directory(
    versions_dir: Path,
    exemptions_path: Path | None = None,
    *,
    exemptions_filename: str = _EXEMPTIONS_FILENAME,
) -> list[LintIssue]:
    """Lint every revision in *versions_dir*, applying the exemption registry.

    The registry is *exemptions_path* when given, otherwise
    *exemptions_filename* in the parent directory of *versions_dir* when that
    file exists (the alembic/ directory in the default layout, so tmp_path
    fixtures without one are unaffected). A valid entry suppresses every
    violation of its rule in its file; an entry matching no violation is stale
    and fails as EXEMPTION.
    """
    versions_dir = Path(versions_dir)
    if not versions_dir.is_dir():
        raise FileNotFoundError(f"Alembic versions directory not found: {versions_dir}")
    issues: list[LintIssue] = []
    for path in sorted(versions_dir.glob("*.py")):
        if path.name.startswith("__"):
            continue
        source = path.read_text(encoding="utf-8")
        issues.extend(lint_revision_source(source, str(path)))
    registry = (
        Path(exemptions_path)
        if exemptions_path is not None
        else versions_dir.parent / exemptions_filename
    )
    if exemptions_path is not None or registry.is_file():
        exemptions, registry_issues = _load_exemptions(registry)
        issues.extend(registry_issues)
        for exemption in exemptions:
            matched = [
                issue
                for issue in issues
                if issue.code == exemption.rule_id and Path(issue.path).name == exemption.file_name
            ]
            if not matched:
                issues.append(
                    LintIssue(
                        str(registry),
                        1,
                        "EXEMPTION",
                        f"stale exemption for {exemption.file_name} {exemption.rule_id}: "
                        f"no matching violation (reason: {exemption.reason})",
                    )
                )
            else:
                for issue in matched:
                    issues.remove(issue)
    issues.sort(key=lambda issue: (issue.path, issue.line, issue.code))
    return issues


def lint_repository(config: MigrationLintConfig) -> list[LintIssue]:
    """Lint the versions directory and exemption registry named by *config*."""
    return lint_directory(
        config.resolved_versions_dir,
        exemptions_path=config.resolved_exemptions_path,
        exemptions_filename=config.exemptions_filename,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    default_versions_dir: Path | None = None,
    default_exemptions_path: Path | None = None,
    default_exemptions_filename: str = _EXEMPTIONS_FILENAME,
) -> int:
    parser = argparse.ArgumentParser(
        description="Static expand/contract lint for Alembic revisions."
    )
    parser.add_argument(
        "versions_dir",
        nargs="?",
        default=None,
        help="Alembic versions directory (default: <repo>/alembic/versions)",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Repository root for the default versions directory (default: cwd)",
    )
    parser.add_argument(
        "--exemptions",
        default=None,
        help="Exemption registry TOML (default: auto-discovered next to the "
        "versions directory, i.e. alembic/migration_lint_exemptions.toml "
        "in the default layout)",
    )
    parser.add_argument(
        "--exemptions-filename",
        default=default_exemptions_filename,
        help="Filename auto-discovered next to the versions directory",
    )
    args = parser.parse_args(argv)
    repo_root = Path(args.repo_root) if args.repo_root else Path.cwd()
    if args.versions_dir:
        versions_dir = _resolve_against_repo(repo_root, Path(args.versions_dir))
    elif default_versions_dir is not None:
        versions_dir = _resolve_against_repo(repo_root, Path(default_versions_dir))
    else:
        versions_dir = repo_root / "alembic" / "versions"
    if args.exemptions:
        exemptions_path: Path | None = _resolve_against_repo(repo_root, Path(args.exemptions))
    elif default_exemptions_path is not None:
        exemptions_path = _resolve_against_repo(repo_root, Path(default_exemptions_path))
    else:
        exemptions_path = None
    try:
        issues = lint_directory(
            versions_dir,
            exemptions_path=exemptions_path,
            exemptions_filename=args.exemptions_filename,
        )
    except FileNotFoundError as exc:
        print(f"migration-lint: {exc}", file=sys.stderr)
        return 2
    for issue in issues:
        print(issue)
    if issues:
        print(f"migration-lint: {len(issues)} issue(s) found", file=sys.stderr)
        return 1
    print(f"migration-lint: OK ({versions_dir})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
