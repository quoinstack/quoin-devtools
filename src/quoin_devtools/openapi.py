"""Shared OpenAPI snapshot shaping, validation and deterministic export.

Repositories supply their own app import/bootstrap callbacks and their own
allowlists or cross-checks. This module provides deterministic JSON rendering
and freshness checks, path selection, unreferenced-schema pruning, operation-ID
and security validation, and an export entry point that handles
write-versus-check semantics.
"""

from __future__ import annotations

import copy
import json
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any

HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
HTTP_METHOD_SET = frozenset(HTTP_METHODS)


def render_json(
    document: Mapping[str, Any],
    *,
    indent: int = 2,
    sort_keys: bool = True,
    ensure_ascii: bool = True,
) -> str:
    """Render deterministic JSON with a single trailing newline."""
    return (
        json.dumps(
            document,
            indent=indent,
            sort_keys=sort_keys,
            ensure_ascii=ensure_ascii,
        )
        + "\n"
    )


render_openapi = render_json


def _normalized_text(text: str) -> str:
    return text.replace("\r\n", "\n")


def check_rendered(path: Path, rendered: str) -> bool:
    """Whether *path* already contains *rendered* (normalizing line endings)."""
    try:
        existing = Path(path).read_text(encoding="utf-8")
    except OSError:
        return False
    return _normalized_text(existing) == _normalized_text(rendered)


def write_rendered(path: Path, rendered: str) -> None:
    """Write *rendered* as UTF-8 with LF line endings, creating parents."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_normalized_text(rendered), encoding="utf-8", newline="\n")


def iter_operations(
    schema: Mapping[str, Any],
) -> Iterator[tuple[str, str, Mapping[str, Any]]]:
    """Yield ``(path, method, operation)`` in canonical path/HTTP-method order."""
    paths = schema.get("paths")
    if paths is None:
        paths = {}
    if not isinstance(paths, Mapping):
        raise ValueError("OpenAPI schema has no paths object")
    for path, item in sorted(paths.items()):
        if not isinstance(item, Mapping):
            continue
        for method in HTTP_METHODS:
            operation = item.get(method)
            if isinstance(operation, Mapping):
                yield path, method, operation


def operations(paths: Mapping[str, Any]) -> set[tuple[str, str]]:
    """``(METHOD, path)`` pairs present in a paths object."""
    return {
        (method.upper(), path)
        for path, item in paths.items()
        if isinstance(item, Mapping)
        for method in item
        if isinstance(method, str) and method.lower() in HTTP_METHOD_SET
    }


def _prefix_tuple(value: str | Iterable[str] | None) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(value)


def select_paths(
    schema: dict[str, Any],
    *,
    kept: Iterable[str] | None = None,
    included_prefix: str | Iterable[str] | None = None,
    excluded_prefix: str | Iterable[str] | None = None,
) -> None:
    """Filter ``schema["paths"]`` in place by allowlist and/or prefix rules."""
    paths = schema.get("paths")
    if not isinstance(paths, dict):
        raise ValueError("OpenAPI schema has no paths object")
    allowed = set(kept) if kept is not None else None
    included = _prefix_tuple(included_prefix)
    excluded = _prefix_tuple(excluded_prefix)
    filtered: dict[str, Any] = {}
    for path, item in paths.items():
        if allowed is not None and path not in allowed:
            continue
        if included and not path.startswith(included):
            continue
        if excluded and path.startswith(excluded):
            continue
        filtered[path] = item
    schema["paths"] = filtered


def _schema_refs(node: Any, found: set[str]) -> None:
    if isinstance(node, Mapping):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
            found.add(ref.removeprefix("#/components/schemas/"))
        for value in node.values():
            _schema_refs(value, found)
    elif isinstance(node, (list, tuple)):
        for value in node:
            _schema_refs(value, found)


def prune_unreferenced_schemas(schema: dict[str, Any]) -> None:
    """Drop component schemas no remaining path, component or schema references."""
    components = schema.get("components")
    if not isinstance(components, dict):
        return
    stored = components.get("schemas")
    if not isinstance(stored, dict) or not stored:
        return
    pending: set[str] = set()
    for key, value in schema.items():
        if key == "components":
            continue
        _schema_refs(value, pending)
    for key, value in components.items():
        if key == "schemas":
            continue
        _schema_refs(value, pending)
    kept: set[str] = set()
    while pending:
        name = pending.pop()
        if name in kept or name not in stored:
            continue
        kept.add(name)
        _schema_refs(stored[name], pending)
    components["schemas"] = {name: value for name, value in stored.items() if name in kept}


def validate_operation_ids(
    schema: Mapping[str, Any],
    *,
    expected: Mapping[str, str] | None = None,
    expected_exhaustive: bool = True,
) -> list[str]:
    """Check operationId presence, uniqueness and an optional pinned mapping."""
    problems: list[str] = []
    seen: dict[str, list[str]] = {}
    actual: dict[str, str] = {}
    for path, method, operation in iter_operations(schema):
        route = f"{method.upper()} {path}"
        operation_id = operation.get("operationId")
        if not isinstance(operation_id, str) or not operation_id.strip():
            problems.append(f"{route}: missing explicit operationId")
            continue
        actual[route] = operation_id
        seen.setdefault(operation_id, []).append(route)
    for operation_id, routes in sorted(seen.items()):
        if len(routes) > 1:
            problems.append(
                f"duplicate operationId {operation_id!r} on {', '.join(sorted(routes))}"
            )
    if expected is not None:
        for route in sorted(expected):
            expected_id = expected[route]
            if route not in actual:
                problems.append(f"{route}: expected operation is missing from the schema")
            elif actual[route] != expected_id:
                problems.append(
                    f"{route}: operationId is {actual[route]!r}, expected {expected_id!r}"
                )
        if expected_exhaustive:
            for route in sorted(actual):
                if route not in expected:
                    problems.append(
                        f"{route}: unexpected operation (operationId {actual[route]!r})"
                    )
    return problems


def validate_security(
    schema: Mapping[str, Any],
    *,
    required_schemes: Sequence[str] = (),
    allowed_schemes: Sequence[str] | None = None,
    require_operation_security: bool = False,
) -> list[str]:
    """Validate declared security schemes and per-operation security references."""
    problems: list[str] = []
    components = schema.get("components")
    schemes: Mapping[str, Any] = {}
    if isinstance(components, Mapping):
        raw_schemes = components.get("securitySchemes")
        if raw_schemes is not None:
            if not isinstance(raw_schemes, Mapping):
                problems.append("components.securitySchemes is not an object")
            else:
                schemes = raw_schemes
                for scheme_name, definition in sorted(schemes.items()):
                    if not isinstance(definition, Mapping):
                        problems.append(f"security scheme {scheme_name!r} is not an object")
    allowed = set(allowed_schemes) if allowed_schemes is not None else None
    for scheme_name in sorted(schemes):
        if allowed is not None and scheme_name not in allowed:
            problems.append(f"security scheme {scheme_name!r} is not allowed")
    for scheme_name in required_schemes:
        if scheme_name not in schemes:
            problems.append(
                f"components.securitySchemes is missing required scheme {scheme_name!r}"
            )
    global_security = schema.get("security")
    for path, method, operation in iter_operations(schema):
        route = f"{method.upper()} {path}"
        security = operation.get("security", global_security)
        if security is None:
            if require_operation_security:
                problems.append(f"{route}: missing operation security")
            continue
        if not isinstance(security, list):
            problems.append(f"{route}: operation security is not a list")
            continue
        if require_operation_security and not security:
            problems.append(f"{route}: operation security is empty")
        accepted: set[str] = set()
        for requirement in security:
            if not isinstance(requirement, Mapping):
                problems.append(f"{route}: security requirement is not an object")
                continue
            for scheme_name in requirement:
                accepted.add(str(scheme_name))
                if scheme_name not in schemes:
                    problems.append(
                        f"{route}: references undefined security scheme {scheme_name!r}"
                    )
                if allowed is not None and scheme_name not in allowed:
                    problems.append(f"{route}: security scheme {scheme_name!r} is not allowed")
        for scheme_name in required_schemes:
            if scheme_name not in accepted:
                problems.append(
                    f"{route}: operation does not accept required scheme {scheme_name!r}"
                )
    return problems


def validate_openapi(
    schema: Mapping[str, Any],
    *,
    expected_operation_ids: Mapping[str, str] | None = None,
    expected_exhaustive: bool = True,
    required_schemes: Sequence[str] = (),
    allowed_schemes: Sequence[str] | None = None,
    require_operation_security: bool = False,
) -> list[str]:
    """Run operation-ID and security validation and return all problems."""
    return [
        *validate_operation_ids(
            schema,
            expected=expected_operation_ids,
            expected_exhaustive=expected_exhaustive,
        ),
        *validate_security(
            schema,
            required_schemes=required_schemes,
            allowed_schemes=allowed_schemes,
            require_operation_security=require_operation_security,
        ),
    ]


def _bootstrap_context(
    bootstrap: Callable[[], AbstractContextManager[Any] | None] | None,
) -> AbstractContextManager[Any]:
    if bootstrap is None:
        return nullcontext()
    entered = bootstrap()
    return entered if entered is not None else nullcontext()


def build_openapi(
    load_app: Callable[[], Any],
    *,
    bootstrap: Callable[[], AbstractContextManager[Any] | None] | None = None,
    transform: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Load an application, copy its OpenAPI document and optionally transform it.

    ``bootstrap`` runs around the import/loader callback and may return a
    context manager or ``None`` (for callbacks that only set environment
    variables). ``load_app`` returns an object exposing ``openapi()``.
    """
    with _bootstrap_context(bootstrap):
        app = load_app()
        openapi_method = getattr(app, "openapi", None)
        if not callable(openapi_method):
            raise ValueError("application does not expose a callable openapi() method")
        document = copy.deepcopy(openapi_method())
    if not isinstance(document, Mapping):
        raise ValueError("application.openapi() did not return a mapping")
    result = dict(document)
    if transform is not None:
        transform(result)
    return result


def export_openapi(
    output: Path,
    load_app: Callable[[], Any] | None = None,
    *,
    document_provider: Callable[[], Mapping[str, Any]] | None = None,
    document: Mapping[str, Any] | None = None,
    bootstrap: Callable[[], AbstractContextManager[Any] | None] | None = None,
    transform: Callable[[dict[str, Any]], None] | None = None,
    check: bool = False,
    sort_keys: bool = True,
    ensure_ascii: bool = True,
    display: str | None = None,
) -> int:
    """Write or freshness-check an OpenAPI JSON file.

    Provide exactly one of ``load_app``, ``document_provider`` or ``document``.
    Returns 0 when written/current, 1 when ``check=True`` and the file is stale.
    """
    provided = sum(value is not None for value in (load_app, document_provider, document))
    if provided != 1:
        raise ValueError("provide exactly one of load_app, document_provider or document")
    if document is not None:
        result = copy.deepcopy(dict(document))
        if transform is not None:
            transform(result)
    elif document_provider is not None:
        with _bootstrap_context(bootstrap):
            raw = document_provider()
        result = copy.deepcopy(dict(raw))
        if transform is not None:
            transform(result)
    else:
        assert load_app is not None
        result = build_openapi(load_app, bootstrap=bootstrap, transform=transform)
    rendered = render_json(result, sort_keys=sort_keys, ensure_ascii=ensure_ascii)
    target = Path(output)
    label = display if display is not None else str(target)
    if check:
        if not check_rendered(target, rendered):
            print(
                f"{label} is stale; regenerate with the repository's export script",
                file=sys.stderr,
            )
            return 1
        print(f"{label} is up to date")
        return 0
    write_rendered(target, rendered)
    print(f"wrote {label}")
    return 0
