"""OpenAPI contract-check building blocks.

This module is internal to :mod:`quoin_devtools.client`; the public names are
re-exported from that facade for stable imports.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, get_args, get_origin


@dataclass(slots=True)
class ContractReport:
    """Failures block a release; warnings are the incremental-growth list."""

    registered: int = 0
    typed: frozenset[str] = frozenset()
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    metrics: dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.failures

    def render(self, title: str = "OpenAPI contract check") -> str:
        lines = [title]
        base = (
            f"registered operations: {self.registered} (typed resource methods: {len(self.typed)})"
        )
        lines.append(base)
        for name, value in sorted(self.metrics.items()):
            lines.append(f"{name}: {value}")
        lines.extend(f"warning: {warning}" for warning in self.warnings)
        lines.extend(f"failure: {failure}" for failure in self.failures)
        lines.append(f"{len(self.failures)} failure(s), {len(self.warnings)} warning(s)")
        return "\n".join(lines)


def normalize_schema_name(name: str) -> str:
    """Normalize a schema/model name the way generated model names collapse."""
    return re.sub(r"[^0-9A-Za-z]", "", name)


def schema_index(schemas: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """Index component schemas by normalized name (first spelling wins)."""
    index: dict[str, Mapping[str, Any]] = {}
    for name, schema in schemas.items():
        if isinstance(schema, Mapping):
            index.setdefault(normalize_schema_name(name), schema)
    return index


def resolve_ref(value: Any, snapshot: Mapping[str, Any]) -> Any:
    """Resolve a local ``#/...`` JSON pointer against *snapshot*."""
    ref = value.get("$ref") if isinstance(value, Mapping) else None
    if not ref or not isinstance(ref, str):
        return value
    if not ref.startswith("#/"):
        return value
    target: Any = snapshot
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        target = target[part]
    return target


def path_placeholders(path: str) -> tuple[str, ...]:
    """Path-template parameter names in order."""
    return tuple(match.group(1) for match in re.finditer(r"\{([^{}]+)\}", path))


def declared_path_parameters(
    document: Mapping[str, Any],
    *,
    path_item: Mapping[str, Any] | None = None,
    snapshot: Mapping[str, Any] | None = None,
) -> set[str]:
    """Path-parameter names declared at path-item and/or operation level."""
    names: set[str] = set()
    parameters = [*(path_item or {}).get("parameters", ()), *document.get("parameters", ())]
    for parameter in parameters:
        resolved = resolve_ref(parameter, snapshot) if snapshot is not None else parameter
        if (
            isinstance(resolved, Mapping)
            and resolved.get("in") == "path"
            and isinstance(resolved.get("name"), str)
        ):
            names.add(resolved["name"])
    return names


def check_operation_path_parameters(
    report: ContractReport,
    *,
    operation_id: str,
    path: str,
    operation_params: Iterable[str],
    document: Mapping[str, Any],
    path_item: Mapping[str, Any] | None = None,
    snapshot: Mapping[str, Any] | None = None,
) -> None:
    """Cross-check operation path params against placeholders and the contract."""
    placeholders = set(path_placeholders(path))
    declared = declared_path_parameters(document, path_item=path_item, snapshot=snapshot)
    declared_on_operation = set(operation_params)
    for name in sorted(placeholders):
        if name not in declared_on_operation:
            report.failures.append(
                f"{operation_id}: contract path parameter {name!r} is not declared on the operation"
            )
        if name not in declared:
            report.failures.append(
                f"{operation_id}: path parameter {name!r} is not declared in the contract operation"
            )
    for name in sorted(declared_on_operation - placeholders):
        report.failures.append(
            f"{operation_id}: operation path parameter {name!r} does not appear in {path}"
        )


def bearer_reachable(security: Any) -> bool:
    """Whether an operation security list contains a bearerAuth requirement."""
    if not isinstance(security, list):
        return False
    return any(
        isinstance(requirement, Mapping) and "bearerAuth" in requirement for requirement in security
    )


def request_schema(
    document: Mapping[str, Any], media_type: str = "application/json"
) -> Mapping[str, Any] | None:
    """The request-body schema for *media_type*, when present."""
    body = document.get("requestBody")
    if not isinstance(body, Mapping):
        return None
    content = body.get("content")
    media = content.get(media_type) if isinstance(content, Mapping) else None
    schema = media.get("schema") if isinstance(media, Mapping) else None
    return schema if isinstance(schema, Mapping) else None


def success_schema(
    document: Mapping[str, Any], media_type: str = "application/json"
) -> Mapping[str, Any] | None:
    """The first 2xx response schema for *media_type*, when present."""
    for status, response in (document.get("responses") or {}).items():
        if not str(status).startswith("2"):
            continue
        if not isinstance(response, Mapping):
            continue
        content = response.get("content")
        media = content.get(media_type) if isinstance(content, Mapping) else None
        schema = media.get("schema") if isinstance(media, Mapping) else None
        if isinstance(schema, Mapping):
            return schema
    return None


def model_required_fields(model: object) -> frozenset[str]:
    """Required field names of a Pydantic-v2-style model (duck-typed)."""
    fields = getattr(model, "model_fields", None)
    if not isinstance(fields, Mapping):
        return frozenset()
    required: set[str] = set()
    for name, info in fields.items():
        is_required = getattr(info, "is_required", None)
        if callable(is_required):
            if is_required():
                required.add(str(name))
        elif getattr(info, "default", ...) is ...:
            required.add(str(name))
    return frozenset(required)


def is_root_model(model: object) -> bool:
    """Detect a Pydantic RootModel-style model via its sole ``root`` field."""
    fields = getattr(model, "model_fields", None)
    return isinstance(fields, Mapping) and set(fields) == {"root"}


def _resolve_schema(
    schema: Mapping[str, Any] | None,
    schema_index_map: Mapping[str, Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    if schema is None:
        return None
    ref = schema.get("$ref")
    if isinstance(ref, str):
        return schema_index_map.get(normalize_schema_name(ref.rsplit("/", 1)[-1]))
    return schema


def _check_root_model(
    report: ContractReport,
    *,
    operation_id: str,
    role: str,
    model: Any,
    name: str,
    schema: Mapping[str, Any],
) -> None:
    root_field = getattr(model, "model_fields", {}).get("root")
    if root_field is None:
        return
    annotation = getattr(root_field, "annotation", None)
    arguments = get_args(annotation)
    items = schema.get("items")
    if not isinstance(items, Mapping):
        return
    ref = items.get("$ref")
    if isinstance(ref, str):
        expected = normalize_schema_name(ref.rsplit("/", 1)[-1])
        actual = arguments[0] if arguments else None
        actual_name = getattr(actual, "__name__", str(actual))
        if normalize_schema_name(actual_name) != expected:
            report.failures.append(
                f"{operation_id}: {role} model {name} holds {actual_name}"
                f" but the schema array items are {ref.rsplit('/', 1)[-1]}"
            )
    elif items.get("type") == "string" and (not arguments or arguments[0] is not str):
        report.failures.append(f"{operation_id}: {role} model {name} is not a list[str]")


def check_generated_model(
    report: ContractReport,
    *,
    operation_id: str,
    role: str,
    model: Any,
    schema: Mapping[str, Any] | None,
    schema_index_map: Mapping[str, Mapping[str, Any]],
    generated_module: object,
    allow_list_model: bool = False,
    check_required: bool = True,
) -> None:
    """Check a generated model against its contract schema and required fields."""
    if model is None:
        return
    base = model
    unwrapped_list = False
    if allow_list_model and get_origin(model) is list:
        arguments = get_args(model)
        if len(arguments) != 1:
            report.failures.append(f"{operation_id}: {role} list model has no single item type")
            return
        base = arguments[0]
        unwrapped_list = True
    name = getattr(base, "__name__", None)
    if not isinstance(name, str):
        report.failures.append(f"{operation_id}: {role} model has no class name")
        return
    if getattr(generated_module, name, None) is not base:
        report.failures.append(f"{operation_id}: {role} model {name} is not a generated wire model")
        return
    resolved = _resolve_schema(schema, schema_index_map)
    if resolved is None:
        report.failures.append(f"{operation_id}: {role} model {name} has no schema in the contract")
        return
    if unwrapped_list:
        items = resolved.get("items")
        if isinstance(items, Mapping):
            item_resolved = _resolve_schema(items, schema_index_map)
            if item_resolved is None:
                report.failures.append(
                    f"{operation_id}: {role} list model {name} has no item schema in the contract"
                )
                return
            resolved = item_resolved
        elif resolved.get("type") == "array":
            report.failures.append(
                f"{operation_id}: {role} list model {name} has no item schema in the contract"
            )
            return
    if is_root_model(base):
        _check_root_model(
            report,
            operation_id=operation_id,
            role=role,
            model=base,
            name=name,
            schema=resolved,
        )
        return
    if not check_required:
        return
    generated_required = model_required_fields(base)
    contract_required = set(resolved.get("required") or ())
    extra = sorted(generated_required - contract_required)
    if extra:
        report.failures.append(
            f"{operation_id}: {role} model {name} requires {extra} but the contract schema does not"
        )
