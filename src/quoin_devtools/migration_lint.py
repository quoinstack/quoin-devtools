"""Static expand/contract lint for Alembic revisions.

The database is upgraded in place by every replica at startup while old
replicas are still serving (see the Schema migrations section of
docs/development.md), so an
Alembic ``upgrade()`` must be backward compatible with the previous release's
code: expand first, contract in a later release. This script inspects each
revision's ``upgrade()`` (and local helper functions it calls) with the AST
and rejects destructive/non-expand DDL unless the statement carries a
justified waiver comment.

This module is shared by the Quoin repositories as
``quoin_devtools.migration_lint`` (standard library only, no repo imports).
Host-specific paths and waiver/exemption locations are configuration: use
:class:`MigrationLintConfig`, the keyword arguments on :func:`main`, or the
``quoin-migration-lint`` console script. Host-specific disposition of shipped
revisions lives outside this module (see "Exemption registry" below), never in
edited revision files.

Usage:
    quoin-migration-lint
    quoin-migration-lint path/to/alembic/versions
    quoin-migration-lint --repo-root path/to/repo

Waiver syntax (line-scoped to the op call statement, trailing or directly
above it, no blank line between):

    # migration-lint: waive MIG001 -- the column was unused since 0001
    op.drop_column("agents", "legacy")

The Alembic ``op`` binding is resolved per revision, not assumed to be the
literal name ``op``: ``from alembic import op [as <alias>]``,
``import alembic.op as <alias>``, ``import alembic [as <alias>]`` (``<alias>.op``),
and simple assignments (``<alias> = op``) are all tracked. Operations on a
``with <op>.batch_alter_table(<table>) as <batch>:`` receiver (``<batch>.drop_column``,
``<batch>.alter_column``, ``<batch>.add_column``, ``<batch>.create_index``,
``<batch>.drop_constraint``) are checked under the same rules. A single
``alter_column`` call can raise several rules (rename + retype + NOT NULL);
each rule needs its own matching waiver.

Existence-guarded drop_column exemption (MIG001 only, non-batch
op.drop_column only): the call is not flagged when it executes only
after a membership test on the very column being dropped, against a
container that is get_columns-derived for the drop's table at the guard.
Concretely, the container's reaching definition at the test -- its latest
assignment before the test in source order, with a reassignment before
the guard killing the earlier value and an assignment after the guard
not counting -- must be an inspector.get_columns(...) result (directly
or via a comprehension/call over it, where the inspector itself reaches
that expression from sqlalchemy.inspect(...)), or the return value of a
module helper whose every non-None return is derived from its own
inspector.get_columns(...) result under the same rule. Helper table
parameters resolve from the call site; table arguments resolve from
literals and string constants/locals, and where both the container's
table and the drop's table resolve they must be equal. Positive-branch,
else-of-absence, and early-exit-absence membership shapes qualify;
nothing else does. Non-column containers (get_table_names() or
get_indexes() results, the bare inspector object), literal sets,
parameters, assignments after the guard or reassigned away from a
columns container before it, dead-code inspect()/get_columns() calls in
a helper that returns something else, and wrong-table containers never
qualify. The guard makes the drop idempotent when the revision is
replayed against a database already at the current schema; it does not
exempt any other rule. In particular an existence guard does NOT exempt
create_index (MIG009): when the guarded index really is created on a
pre-existing table it still blocks writes in transaction, so the
concurrent pattern (or a registry entry for a shipped revision) is
still required.

Exemption registry: shipped revisions cannot be edited, so a host repo
records each accepted hit in migration_lint_exemptions.toml in the
parent directory of the versions directory (alembic/ for the default
layout), auto-discovered by lint_directory (override with
--exemptions PATH). Each [[exemptions]] entry carries file
(revision basename), rule and a non-blank reason, and suppresses
every violation of that rule in that file. Malformed TOML, unknown keys,
unknown rule ids, blank/placeholder reasons, duplicate entries, and stale
entries that match no violation all fail as EXEMPTION, and invalid
entries never suppress a violation. Entries are for already-shipped
revisions only, each with its own stated technical reason; new revisions
use the concurrent pattern or a line-scoped waiver pragma instead.

downgrade() is not linted: it is not executed during a rolling upgrade
and is already documented as an unsafe undo. Raw SQL in ``op.execute(...)``
is not parsed by this static check.
"""

from __future__ import annotations

import tokenize as tokenize

from quoin_devtools._migration_lint_ast import (
    _analyze_function as _analyze_function,
)
from quoin_devtools._migration_lint_ast import (
    _branch_exits as _branch_exits,
)
from quoin_devtools._migration_lint_ast import (
    _build_parents as _build_parents,
)
from quoin_devtools._migration_lint_ast import (
    _call_arg as _call_arg,
)
from quoin_devtools._migration_lint_ast import (
    _classify_call as _classify_call,
)
from quoin_devtools._migration_lint_ast import (
    _column_key as _column_key,
)
from quoin_devtools._migration_lint_ast import (
    _enclosing_stmt as _enclosing_stmt,
)
from quoin_devtools._migration_lint_ast import (
    _expr_state as _expr_state,
)
from quoin_devtools._migration_lint_ast import (
    _FuncAnalysis as _FuncAnalysis,
)
from quoin_devtools._migration_lint_ast import (
    _GuardContext as _GuardContext,
)
from quoin_devtools._migration_lint_ast import (
    _inside_autocommit_block as _inside_autocommit_block,
)
from quoin_devtools._migration_lint_ast import (
    _is_autocommit_block as _is_autocommit_block,
)
from quoin_devtools._migration_lint_ast import (
    _is_columns_state as _is_columns_state,
)
from quoin_devtools._migration_lint_ast import (
    _is_existence_guarded_drop as _is_existence_guarded_drop,
)
from quoin_devtools._migration_lint_ast import (
    _is_inspect_call as _is_inspect_call,
)
from quoin_devtools._migration_lint_ast import (
    _is_membership_test as _is_membership_test,
)
from quoin_devtools._migration_lint_ast import (
    _is_op_receiver as _is_op_receiver,
)
from quoin_devtools._migration_lint_ast import (
    _literal_str as _literal_str,
)
from quoin_devtools._migration_lint_ast import (
    _module_string_globals as _module_string_globals,
)
from quoin_devtools._migration_lint_ast import (
    _param_names as _param_names,
)
from quoin_devtools._migration_lint_ast import (
    _proved_absent_when_true as _proved_absent_when_true,
)
from quoin_devtools._migration_lint_ast import (
    _proved_present_when_true as _proved_present_when_true,
)
from quoin_devtools._migration_lint_ast import (
    _qualifying_helper_returns as _qualifying_helper_returns,
)
from quoin_devtools._migration_lint_ast import (
    _resolve_helper_call_table as _resolve_helper_call_table,
)
from quoin_devtools._migration_lint_ast import (
    _resolve_op_names as _resolve_op_names,
)
from quoin_devtools._migration_lint_ast import (
    _resolve_table_name as _resolve_table_name,
)
from quoin_devtools._migration_lint_ast import (
    _sqlalchemy_import_names as _sqlalchemy_import_names,
)
from quoin_devtools._migration_lint_ast import (
    _target_names as _target_names,
)
from quoin_devtools._migration_lint_engine import (
    MigrationLintConfig as MigrationLintConfig,
)
from quoin_devtools._migration_lint_engine import (
    _resolve_against_repo as _resolve_against_repo,
)
from quoin_devtools._migration_lint_engine import (
    lint_directory as lint_directory,
)
from quoin_devtools._migration_lint_engine import (
    lint_repository as lint_repository,
)
from quoin_devtools._migration_lint_engine import (
    lint_revision_source as lint_revision_source,
)
from quoin_devtools._migration_lint_engine import (
    main as main,
)
from quoin_devtools._migration_lint_exemptions import (
    _Exemption as _Exemption,
)
from quoin_devtools._migration_lint_exemptions import (
    _load_exemptions as _load_exemptions,
)
from quoin_devtools._migration_lint_rules import (
    _EXEMPTIONS_FILENAME as _EXEMPTIONS_FILENAME,
)
from quoin_devtools._migration_lint_rules import (
    _OP_ATTRS as _OP_ATTRS,
)
from quoin_devtools._migration_lint_rules import (
    _PLACEHOLDER_REASONS as _PLACEHOLDER_REASONS,
)
from quoin_devtools._migration_lint_rules import (
    _PRAGMA_MARKER as _PRAGMA_MARKER,
)
from quoin_devtools._migration_lint_rules import (
    _PRAGMA_RE as _PRAGMA_RE,
)
from quoin_devtools._migration_lint_rules import (
    RULES as RULES,
)
from quoin_devtools._migration_lint_rules import (
    LintIssue as LintIssue,
)
from quoin_devtools._migration_lint_rules import (
    _call_violations as _call_violations,
)
from quoin_devtools._migration_lint_rules import (
    _collect_comments as _collect_comments,
)
from quoin_devtools._migration_lint_rules import (
    _leading_comment_lines as _leading_comment_lines,
)
from quoin_devtools._migration_lint_rules import (
    _parse_pragmas as _parse_pragmas,
)
from quoin_devtools._migration_lint_rules import (
    _Waiver as _Waiver,
)

__all__ = [
    "LintIssue",
    "MigrationLintConfig",
    "RULES",
    "lint_directory",
    "lint_repository",
    "lint_revision_source",
    "main",
]

if __name__ == "__main__":
    raise SystemExit(main())
