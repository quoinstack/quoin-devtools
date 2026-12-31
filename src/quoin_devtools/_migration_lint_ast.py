"""AST navigation and guard-analysis helpers for migration lint."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import TypeGuard


def _literal_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _call_arg(call: ast.Call, position: int, keywords: tuple[str, ...]) -> ast.AST | None:
    for keyword in call.keywords:
        if keyword.arg in keywords:
            return keyword.value
    if len(call.args) > position:
        return call.args[position]
    return None


def _build_parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _enclosing_stmt(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> ast.stmt | None:
    current: ast.AST = node
    while current in parents:
        current = parents[current]
        if isinstance(current, ast.stmt):
            return current
    return None


def _is_op_receiver(node: ast.AST, op_names: set[str], alembic_names: set[str]) -> bool:
    """True if *node* denotes the Alembic operations object ``op``."""
    if isinstance(node, ast.Name):
        return node.id in op_names
    if isinstance(node, ast.Attribute) and node.attr == "op":
        return isinstance(node.value, ast.Name) and node.value.id in alembic_names
    return False


def _is_autocommit_block(node: ast.AST, op_names: set[str], alembic_names: set[str]) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if not isinstance(func, ast.Attribute) or func.attr != "autocommit_block":
        return False
    inner = func.value
    if not isinstance(inner, ast.Call):
        return False
    inner_func = inner.func
    return (
        isinstance(inner_func, ast.Attribute)
        and inner_func.attr == "get_context"
        and _is_op_receiver(inner_func.value, op_names, alembic_names)
    )


def _inside_autocommit_block(
    call: ast.Call,
    parents: dict[ast.AST, ast.AST],
    op_names: set[str],
    alembic_names: set[str],
) -> bool:
    current: ast.AST = call
    while current in parents:
        current = parents[current]
        if isinstance(current, (ast.With, ast.AsyncWith)):
            for item in current.items:
                if _is_autocommit_block(item.context_expr, op_names, alembic_names):
                    return True
    return False


def _resolve_op_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Resolve ``op`` aliases from imports and simple assignments.

    Seeds ``{"op"}`` (the conventional Alembic template name) and adds names
    bound by ``from alembic import op [as x]``, ``import alembic.op as x``,
    ``import alembic [as x]``, and ``x = <op receiver>`` assignments anywhere
    in the file (iterated to a fixpoint for chained assignments).
    """
    op_names: set[str] = {"op"}
    alembic_names: set[str] = {"alembic"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "alembic":
            for alias in node.names:
                if alias.name == "op":
                    op_names.add(alias.asname or "op")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "alembic.op" and alias.asname:
                    op_names.add(alias.asname)
                elif alias.name == "alembic":
                    alembic_names.add(alias.asname or "alembic")
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                targets = [node.targets[0]]
                value = node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets = [node.target]
                value = node.value
            else:
                continue
            if value is None or not _is_op_receiver(value, op_names, alembic_names):
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in op_names:
                    op_names.add(target.id)
                    changed = True
    return op_names, alembic_names


def _classify_call(
    call: ast.Call,
    parents: dict[ast.AST, ast.AST],
    op_names: set[str],
    alembic_names: set[str],
) -> tuple[str | None, str | None]:
    """Classify a call as an ``op`` operation or a batch operation.

    Returns ``(attr, batch_table)`` where ``batch_table`` is not ``None`` when
    the receiver is bound by ``with <op>.batch_alter_table(<table>) as <recv>:``
    (``"?"`` if the table argument is not a literal). ``(None, None)`` means
    the call is on neither receiver.
    """
    func = call.func
    if not isinstance(func, ast.Attribute):
        return None, None
    receiver = func.value
    if _is_op_receiver(receiver, op_names, alembic_names):
        return func.attr, None
    if isinstance(receiver, ast.Name):
        current: ast.AST = call
        while current in parents:
            current = parents[current]
            if isinstance(current, (ast.With, ast.AsyncWith)):
                for item in current.items:
                    if not (
                        isinstance(item.optional_vars, ast.Name)
                        and item.optional_vars.id == receiver.id
                    ):
                        continue
                    ctx = item.context_expr
                    if not isinstance(ctx, ast.Call):
                        continue
                    ctx_func = ctx.func
                    if (
                        isinstance(ctx_func, ast.Attribute)
                        and ctx_func.attr == "batch_alter_table"
                        and _is_op_receiver(ctx_func.value, op_names, alembic_names)
                    ):
                        table = _literal_str(_call_arg(ctx, 0, ("table_name", "name")))
                        return func.attr, table or "?"
            if isinstance(current, ast.FunctionDef):
                break
    return None, None


def _sqlalchemy_import_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Names bound to the sqlalchemy module and its inspect function."""
    module_names = {"sqlalchemy"}
    inspect_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sqlalchemy":
                    module_names.add(alias.asname or "sqlalchemy")
        elif isinstance(node, ast.ImportFrom) and node.module == "sqlalchemy":
            for alias in node.names:
                if alias.name == "inspect":
                    inspect_names.add(alias.asname or "inspect")
    return module_names, inspect_names


def _is_inspect_call(node: ast.AST, module_names: set[str], inspect_names: set[str]) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == "inspect":
        return isinstance(func.value, ast.Name) and func.value.id in module_names
    return isinstance(func, ast.Name) and func.id in inspect_names


def _module_string_globals(tree: ast.Module) -> dict[str, str]:
    """Module-level names bound to a string literal (e.g. a table constant)."""
    globals_map: dict[str, str] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            globals_map[node.targets[0].id] = node.value.value
    return globals_map


def _is_columns_state(state: object) -> TypeGuard[tuple[str, str | tuple[str, str] | None]]:
    return isinstance(state, tuple) and len(state) == 2 and state[0] == "columns"


def _resolve_table_name(
    node: ast.AST | None, env: dict[str, object], globals_map: dict[str, str]
) -> str | tuple[str, str] | None:
    """Resolve a table argument to a literal name where statically possible.

    Returns the string for literals and for names whose reaching
    definition in env (or a module-level string global) is that literal,
    ("param", name) for a bare function parameter, or None when the table
    cannot be resolved at this point.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        state = env.get(node.id)
        if (
            isinstance(state, tuple)
            and len(state) == 2
            and state[0] == "literal"
            and isinstance(state[1], str)
        ):
            return state[1]
        if isinstance(state, tuple) and len(state) == 2 and state[0] == "param":
            return ("param", node.id)
        return globals_map.get(node.id)
    return None


@dataclass(frozen=True)
class _GuardContext:
    module_names: set[str]
    inspect_names: set[str]
    # Qualifying helper name -> (return-state template, positional param names).
    # The template is a ("columns", table-key) state whose table key may be
    # ("param", name) when the helper's get_columns call uses its parameter.
    helper_returns: dict[str, tuple[object, list[str]]]
    globals_map: dict[str, str]


def _param_names(function: ast.FunctionDef) -> list[str]:
    return [arg.arg for arg in (*function.args.posonlyargs, *function.args.args)]


def _resolve_helper_call_table(
    call: ast.Call, env: dict[str, object], ctx: _GuardContext
) -> str | tuple[str, str] | None:
    """Table key a qualifying helper call's result was built from, or None."""
    if not isinstance(call.func, ast.Name):
        return None
    entry = ctx.helper_returns.get(call.func.id)
    if entry is None:
        return None
    template, params = entry
    if not _is_columns_state(template):
        return None
    table = template[1]
    if not (isinstance(table, tuple) and len(table) == 2 and table[0] == "param"):
        return table
    param_name = table[1]
    arg_node: ast.AST | None = None
    for keyword in call.keywords:
        if keyword.arg == param_name:
            arg_node = keyword.value
            break
    if arg_node is None and param_name in params:
        index = params.index(param_name)
        if index < len(call.args):
            arg_node = call.args[index]
    if arg_node is None:
        return None
    return _resolve_table_name(arg_node, env, ctx.globals_map)


def _expr_state(node: ast.AST | None, env: dict[str, object], ctx: _GuardContext) -> object:
    """Provenance state of an expression under the reaching env at its point.

    States: "inspector" (assigned from sqlalchemy.inspect(...)), ("columns",
    table-key) (derived from an inspector get_columns(...) call for that
    table -- directly, via a comprehension/call over such a result, or via
    a qualifying helper call), ("literal", text), ("param", name), the
    "none_return" marker (None constant / bare return), or None for
    anything else. A container built from get_table_names()/get_indexes(),
    the bare inspector object, or a literal set is None here, never
    "columns".
    """
    if node is None:
        return None
    if _is_inspect_call(node, ctx.module_names, ctx.inspect_names):
        return "inspector"
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            return ("literal", node.value)
        if node.value is None:
            return "none_return"
        return None
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id in ctx.helper_returns:
            table = _resolve_helper_call_table(node, env, ctx)
            return ("columns", table)
        if isinstance(node.func, ast.Attribute) and node.func.attr == "get_columns":
            receiver_state = _expr_state(node.func.value, env, ctx)
            if receiver_state == "inspector":
                table_node = node.args[0] if node.args else None
                return ("columns", _resolve_table_name(table_node, env, ctx.globals_map))
            return None
    for child in ast.walk(node):
        if (
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr == "get_columns"
            and _expr_state(child.func.value, env, ctx) == "inspector"
        ):
            table_node = child.args[0] if child.args else None
            return ("columns", _resolve_table_name(table_node, env, ctx.globals_map))
        if isinstance(child, ast.Name):
            state = env.get(child.id)
            if _is_columns_state(state):
                return ("columns", state[1])
    return None


@dataclass
class _FuncAnalysis:
    # env snapshot taken before each statement (keyed by id(stmt)): the
    # reaching definitions in source order at that statement.
    stmt_envs: dict[int, dict[str, object]]
    return_states: list[object]


def _target_names(target: ast.AST) -> list[str]:
    return [node.id for node in ast.walk(target) if isinstance(node, ast.Name)]


def _analyze_function(function: ast.FunctionDef, ctx: _GuardContext) -> _FuncAnalysis:
    """Source-order reaching-definition walk of one function.

    Statements are visited in source order (entering bodies/branches in
    order); env maps each name to the state of its latest assignment
    before the current point, so a later assignment replaces (kills) an
    earlier one and assignments after a guard are invisible at the guard.
    Parameters start as ("param", name). Return statements record their
    expression state for helper qualification.
    """
    env: dict[str, object] = {}
    for param in _param_names(function):
        env[param] = ("param", param)
    stmt_envs: dict[int, dict[str, object]] = {}
    return_states: list[object] = []

    def process_list(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            stmt_envs[id(stmt)] = dict(env)
            process_stmt(stmt)

    def process_stmt(stmt: ast.stmt) -> None:
        if isinstance(stmt, ast.Assign):
            state = _expr_state(stmt.value, env, ctx)
            single_name = len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
            for target in stmt.targets:
                for name in _target_names(target):
                    env[name] = state if single_name else None
        elif isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None and isinstance(stmt.target, ast.Name):
                env[stmt.target.id] = _expr_state(stmt.value, env, ctx)
        elif isinstance(stmt, ast.Return):
            return_states.append(
                _expr_state(stmt.value, env, ctx) if stmt.value is not None else "none_return"
            )
        elif isinstance(stmt, ast.If):
            process_list(stmt.body)
            process_list(stmt.orelse)
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            for name in _target_names(stmt.target):
                env[name] = None
            process_list(stmt.body)
            process_list(stmt.orelse)
        elif isinstance(stmt, ast.While):
            process_list(stmt.body)
            process_list(stmt.orelse)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                if item.optional_vars is not None:
                    for name in _target_names(item.optional_vars):
                        env[name] = None
            process_list(stmt.body)
        elif isinstance(stmt, ast.Try):
            process_list(stmt.body)
            for handler in stmt.handlers:
                process_list(handler.body)
            process_list(stmt.orelse)
            process_list(stmt.finalbody)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        else:
            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, ast.stmt):
                    stmt_envs[id(child)] = dict(env)
                    process_stmt(child)

    process_list(function.body)
    return _FuncAnalysis(stmt_envs=stmt_envs, return_states=return_states)


def _qualifying_helper_returns(
    module_functions: dict[str, ast.FunctionDef],
    module_names: set[str],
    inspect_names: set[str],
    globals_map: dict[str, str],
) -> dict[str, tuple[object, list[str]]]:
    """Helpers whose return value is derived from their own get_columns(...).

    A helper qualifies only when at least one return expression is
    ("columns", ...) state under its own reaching definitions and every
    return is either such a state or a None return. Calls to inspect() /
    get_columns() whose results are discarded (dead code) confer nothing;
    a helper returning a literal set, a table-name/index container, or any
    other non-columns value does not qualify. Computed to a fixpoint so
    helpers may build on other qualifying helpers.
    """
    qualifying: dict[str, tuple[object, list[str]]] = {}
    for _round in range(len(module_functions) + 1):
        changed = False
        ctx = _GuardContext(module_names, inspect_names, qualifying, globals_map)
        for name, function in module_functions.items():
            analysis = _analyze_function(function, ctx)
            states = analysis.return_states
            columns_tables: list[str | tuple[str, str] | None] = []
            disqualified = False
            for state in states:
                if _is_columns_state(state):
                    columns_tables.append(state[1])
                elif state != "none_return":
                    disqualified = True
            if disqualified or not columns_tables:
                continue
            distinct = set(columns_tables)
            table = distinct.pop() if len(distinct) == 1 else None
            template: object = ("columns", table)
            entry = (template, _param_names(function))
            if qualifying.get(name) != entry:
                qualifying[name] = entry
                changed = True
        if not changed:
            break
    return qualifying


def _column_key(node: ast.AST | None) -> tuple[str, str] | None:
    """Identity of a drop_column column argument for guard matching.

    Returns ("name", <variable>) for a bare name (the loop-variable shape
    in shipped guarded revisions), ("literal", <text>) for a string
    literal, or None for anything dynamic -- a dynamic column cannot be
    matched to a guard test, so it can never be existence-guarded.
    """
    if isinstance(node, ast.Name):
        return ("name", node.id)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return ("literal", node.value)
    return None


def _is_membership_test(
    test: ast.AST,
    *,
    want_in: bool,
    env: dict[str, object],
    ctx: _GuardContext,
    column_key: tuple[str, str] | None,
    drop_table: str | None,
) -> bool:
    """True for a direct column [not] in columns-container comparison.

    The member side must be the very column being dropped (same variable
    or same literal). The container side must be ("columns", ...) state
    under the env reaching the test -- a get_columns-derived container for
    a specific table, not the bare inspector, a table/index container, or
    a name whose latest assignment before the test is anything else. Where
    both the container's table and the drop's table resolve to literals,
    they must be equal.
    """
    if column_key is None or not isinstance(test, ast.Compare) or len(test.ops) != 1:
        return False
    if want_in and not isinstance(test.ops[0], ast.In):
        return False
    if not want_in and not isinstance(test.ops[0], ast.NotIn):
        return False
    if _column_key(test.left) != column_key:
        return False
    container_state = _expr_state(test.comparators[0], env, ctx)
    if not _is_columns_state(container_state):
        return False
    container_table = container_state[1]
    return not (
        isinstance(container_table, str)
        and drop_table is not None
        and container_table != drop_table
    )


def _proved_present_when_true(
    test: ast.AST,
    env: dict[str, object],
    ctx: _GuardContext,
    column_key: tuple[str, str] | None,
    drop_table: str | None,
) -> bool:
    """True when test evaluating true guarantees the column is in the container.

    Only membership forms count: a direct in-comparison on the dropped
    column against a get_columns-derived container for the drop's table,
    boolean combinations of such forms, and negation of the corresponding
    absence form. Weaker evidence -- the table exists, the set is
    non-empty, the set is not None -- proves nothing about this column and
    never qualifies.
    """
    if isinstance(test, ast.BoolOp):
        if isinstance(test.op, ast.And):
            return any(
                _proved_present_when_true(value, env, ctx, column_key, drop_table)
                for value in test.values
            )
        return all(
            _proved_present_when_true(value, env, ctx, column_key, drop_table)
            for value in test.values
        )
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return _proved_absent_when_true(test.operand, env, ctx, column_key, drop_table)
    return _is_membership_test(
        test, want_in=True, env=env, ctx=ctx, column_key=column_key, drop_table=drop_table
    )


def _proved_absent_when_true(
    test: ast.AST,
    env: dict[str, object],
    ctx: _GuardContext,
    column_key: tuple[str, str] | None,
    drop_table: str | None,
) -> bool:
    """True when test evaluating true guarantees the column is not in the container."""
    if isinstance(test, ast.BoolOp):
        if isinstance(test.op, ast.Or):
            return any(
                _proved_absent_when_true(value, env, ctx, column_key, drop_table)
                for value in test.values
            )
        return all(
            _proved_absent_when_true(value, env, ctx, column_key, drop_table)
            for value in test.values
        )
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return _proved_present_when_true(test.operand, env, ctx, column_key, drop_table)
    return _is_membership_test(
        test, want_in=False, env=env, ctx=ctx, column_key=column_key, drop_table=drop_table
    )


def _branch_exits(body: list[ast.stmt]) -> bool:
    return any(isinstance(stmt, (ast.Return, ast.Raise, ast.Continue, ast.Break)) for stmt in body)


def _is_existence_guarded_drop(
    call: ast.Call,
    parents: dict[ast.AST, ast.AST],
    analyses: dict[str, _FuncAnalysis],
    ctx: _GuardContext,
) -> bool:
    """True when a drop_column call executes only if its column exists.

    Recognizes exactly two shapes, both requiring a membership test on the
    very column being dropped against a get_columns-derived container for
    the drop's table (see _expr_state), evaluated under the reaching
    definitions at the guard: the call inside a branch whose guard proves
    the column present, or the call after an early-exit guard in the same
    statement list whose test proves the column absent (and whose body
    unconditionally exits). Any other placement is not guarded.
    """
    chain: list[ast.AST] = [call]
    current: ast.AST = call
    function: ast.FunctionDef | None = None
    while current in parents:
        current = parents[current]
        chain.append(current)
        if function is None and isinstance(current, ast.FunctionDef):
            function = current
    if function is None:
        return False
    analysis = analyses.get(function.name)
    if analysis is None:
        return False
    column_key = _column_key(_call_arg(call, 1, ("column_name",)))
    if column_key is None:
        return False
    drop_stmt = _enclosing_stmt(call, parents)
    drop_env = analysis.stmt_envs.get(id(drop_stmt), {}) if drop_stmt is not None else {}
    drop_table_key = _resolve_table_name(
        _call_arg(call, 0, ("table_name",)), drop_env, ctx.globals_map
    )
    drop_table = drop_table_key if isinstance(drop_table_key, str) else None
    for child, parent in zip(chain, chain[1:], strict=False):
        if isinstance(parent, ast.If):
            guard_env = analysis.stmt_envs.get(id(parent), {})
            if child in parent.body and _proved_present_when_true(
                parent.test, guard_env, ctx, column_key, drop_table
            ):
                return True
            if child in parent.orelse and _proved_absent_when_true(
                parent.test, guard_env, ctx, column_key, drop_table
            ):
                return True
        for attr in ("body", "orelse", "finalbody"):
            stmts = getattr(parent, attr, None)
            if not isinstance(stmts, list) or child not in stmts:
                continue
            for stmt in stmts[: stmts.index(child)]:
                if not (isinstance(stmt, ast.If) and _branch_exits(stmt.body)):
                    continue
                guard_env = analysis.stmt_envs.get(id(stmt), {})
                if _proved_absent_when_true(stmt.test, guard_env, ctx, column_key, drop_table):
                    return True
    return False
