"""Generic client tooling helpers: codegen, contract checks and distribution checks.

Client-specific operation registries, wire models and contract policies stay
in each repository. This module centralises the repeated mechanics: invoking
``datamodel-code-generator`` deterministically with isolated ruff formatting,
freshness-checking the generated file, common OpenAPI contract check building
blocks, and wheel/sdist shape inspection.
"""

from __future__ import annotations

import argparse
import ast
import gzip
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from email import message_from_string
from pathlib import Path
from typing import Any, get_args, get_origin

Runner = Callable[..., subprocess.CompletedProcess[Any]]

DEFAULT_GENERATOR_OPTIONS: tuple[str, ...] = (
    "--input-file-type",
    "openapi",
    "--output-model-type",
    "pydantic_v2.BaseModel",
    "--target-python-version",
    "3.14",
    "--use-standard-collections",
    "--use-union-operator",
    "--use-annotated",
    "--field-constraints",
    "--use-default",
    "--deserialize-default-values",
    "enum",
    "--disable-timestamp",
    "--no-formatters",
)
DEFAULT_RUFF_LINE_LENGTH = 100
DEFAULT_RUFF_SELECT = "E,W,F,I,UP,B,C4"


@dataclass(frozen=True)
class CodegenConfig:
    """Repo-owned codegen paths, generator options and formatter policy."""

    root: Path
    input_path: Path
    output_path: Path
    generator_options: tuple[str, ...] = DEFAULT_GENERATOR_OPTIONS
    ruff_line_length: int = DEFAULT_RUFF_LINE_LENGTH
    ruff_select: str = DEFAULT_RUFF_SELECT
    ruff_target_version: str | None = None
    ruff_ignore: tuple[str, ...] = ()
    ruff_unsafe_fixes: bool = False
    append_all: bool = False
    generated_module: str = "datamodel_code_generator"
    ruff_module: str = "ruff"


def _resolve(root: Path, path: Path) -> Path:
    path = Path(path)
    return path if path.is_absolute() else Path(root) / path


def _resolve_output(config: CodegenConfig, output: Path) -> Path:
    root = Path(config.root).resolve()
    path = Path(output)
    return path if path.is_absolute() else root / path


def _input_argument(config: CodegenConfig) -> str:
    root = Path(config.root)
    input_path = _resolve(root, config.input_path)
    try:
        return input_path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return input_path.as_posix()


def build_generator_command(
    config: CodegenConfig,
    output: Path,
    *,
    python_executable: str | None = None,
) -> list[str]:
    """The exact ``python -m datamodel_code_generator`` argv list."""
    python = python_executable or sys.executable
    return [
        python,
        "-m",
        config.generated_module,
        "--input",
        _input_argument(config),
        *config.generator_options,
        "--output",
        str(output),
    ]


def _ruff(config: CodegenConfig, *args: str) -> list[str]:
    return [sys.executable, "-m", config.ruff_module, *args]


def build_ruff_commands(config: CodegenConfig, output: Path) -> list[list[str]]:
    """The isolated formatting/lint-fix argv commands run after generation."""
    line_length = str(config.ruff_line_length)
    format_cmd = _ruff(config, "format", "--isolated", "--line-length", line_length, str(output))
    check_args = ["check", "--isolated", "--fix"]
    if config.ruff_unsafe_fixes:
        check_args.append("--unsafe-fixes")
    if config.ruff_target_version is not None:
        check_args.extend(["--target-version", config.ruff_target_version])
    check_args.extend(["--line-length", line_length, "--select", config.ruff_select])
    if config.ruff_ignore:
        check_args.extend(["--ignore", ",".join(config.ruff_ignore)])
    check_args.append(str(output))
    return [format_cmd, _ruff(config, *check_args), format_cmd]


def module_class_names(source: str) -> list[str]:
    """Every module-level class name in *source*, sorted deterministically."""
    tree = ast.parse(source)
    return sorted(node.name for node in tree.body if isinstance(node, ast.ClassDef))


def append_all_exports(output: Path) -> None:
    """Append an explicit ``__all__`` listing module-level class names."""
    source = output.read_text(encoding="utf-8")
    names = module_class_names(source)
    block = "\n\n__all__ = [\n" + "".join(f'    "{name}",\n' for name in names) + "]\n"
    output.write_text(source.rstrip() + block, encoding="utf-8")


def _run_checked(argv: Sequence[str], *, cwd: Path, runner: Runner | None) -> None:
    run = runner or subprocess.run
    result = run(list(argv), cwd=cwd, check=True)
    returncode = getattr(result, "returncode", 0)
    if isinstance(returncode, int) and returncode != 0:
        raise subprocess.CalledProcessError(returncode, list(argv))


def render_generated(
    config: CodegenConfig,
    output: Path,
    *,
    runner: Runner | None = None,
) -> None:
    """Run codegen, isolated ruff fixes and optional ``__all__`` append."""
    root = Path(config.root).resolve()
    input_path = _resolve(root, config.input_path)
    if not input_path.is_file():
        raise FileNotFoundError(f"OpenAPI input not found: {input_path}")
    target = _resolve_output(config, output)
    target.parent.mkdir(parents=True, exist_ok=True)
    _run_checked(build_generator_command(config, target), cwd=root, runner=runner)
    for command in build_ruff_commands(config, target):
        _run_checked(command, cwd=root, runner=runner)
    if config.append_all:
        append_all_exports(target)
        _run_checked(
            _ruff(
                config,
                "format",
                "--isolated",
                "--line-length",
                str(config.ruff_line_length),
                str(target),
            ),
            cwd=root,
            runner=runner,
        )


def _normalized_bytes(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def is_generated_current(
    config: CodegenConfig,
    output: Path | None = None,
    *,
    runner: Runner | None = None,
) -> bool:
    """Whether *output* equals a fresh generation, byte for byte (LF-normalized)."""
    target = _resolve_output(
        config, Path(output) if output is not None else Path(config.output_path)
    )
    if not target.is_file():
        return False
    with tempfile.TemporaryDirectory() as directory:
        candidate = Path(directory) / target.name
        render_generated(config, candidate, runner=runner)
        return _normalized_bytes(candidate.read_bytes()) == _normalized_bytes(target.read_bytes())


def codegen_main(
    config: CodegenConfig,
    argv: Sequence[str] | None = None,
) -> int:
    """Standard ``--output`` / ``--check`` CLI for a repo's codegen script."""
    parser = argparse.ArgumentParser(
        description="Generate deterministic wire models from an OpenAPI snapshot."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(config.output_path),
        help="destination file",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify the committed file is current instead of rewriting it",
    )
    args = parser.parse_args(argv)
    if args.check:
        if not is_generated_current(config, args.output):
            print(
                f"{args.output} is stale (regenerate with the repository's generate_models script)",
                file=sys.stderr,
            )
            return 1
        print(f"{args.output} is current.")
        return 0
    render_generated(config, args.output)
    print(f"generated {args.output}")
    return 0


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


DEFAULT_FORBIDDEN_WHEEL = re.compile(
    r"(^|/)(tests?|scripts|__pycache__|[.]pytest_cache|[.]mypy_cache|[.]ruff_cache"
    r"|[.]venv)(/|$)"
    r"|(^|/)[.]env([.]|$)"
    r"|(^|/)(uv[.]lock|pyproject[.]toml|[.]coverage)([^/]*)?$"
)
DEFAULT_FORBIDDEN_SDIST = re.compile(
    r"(^|/)([.]import_linter_cache|[.]mypy_cache|[.]pytest_cache|[.]ruff_cache"
    r"|[.]venv|__pycache__|dist|build)(/|$)"
    r"|(^|/)[.]env([.]|$)"
    r"|(^|/)[.]coverage"
)
_GNU_TAR_MAGIC = b"ustar  \x00"
_POSIX_TAR_MAGIC = b"ustar\x0000"
_PAX_TYPEFLAGS = (b"x", b"g")


def normalize_distribution_name(name: str) -> str:
    """PEP 503-style wheel/sdist filename normalization."""
    return re.sub(r"[-_.]+", "_", name).lower()


@dataclass(frozen=True)
class DistributionSpec:
    """Expected publishable distributions and their allowed shape."""

    distribution: str
    version: str
    package: str | None = None
    required_wheel_entries: tuple[str, ...] = ()
    required_sdist_entries: tuple[str, ...] = ("PKG-INFO", "pyproject.toml")
    forbidden_wheel: re.Pattern[str] = DEFAULT_FORBIDDEN_WHEEL
    forbidden_sdist: re.Pattern[str] = DEFAULT_FORBIDDEN_SDIST
    expected_python: str | None = None
    required_dependencies: tuple[str, ...] = ()
    require_py_typed: bool = True
    check_sdist: bool = True
    require_sdist_single_root: bool = True
    require_sdist_pax_headers: bool = False

    def wheel_entries(self) -> tuple[str, ...]:
        entries = list(self.required_wheel_entries)
        if self.package:
            init = f"{self.package}/__init__.py"
            if init not in entries:
                entries.append(init)
            if self.require_py_typed:
                typed = f"{self.package}/py.typed"
                if typed not in entries:
                    entries.append(typed)
        return tuple(entries)


def _wheel_metadata(archive: zipfile.ZipFile) -> dict[str, Any] | None:
    metadata_name = next(
        (name for name in archive.namelist() if name.endswith(".dist-info/METADATA")),
        None,
    )
    if metadata_name is None:
        return None
    parsed = message_from_string(archive.read(metadata_name).decode("utf-8", errors="replace"))
    return {
        "name": parsed.get("Name"),
        "version": parsed.get("Version"),
        "requires_python": parsed.get("Requires-Python"),
        "requires_dist": parsed.get_all("Requires-Dist") or [],
    }


def check_wheel(wheel: Path, spec: DistributionSpec) -> list[str]:
    """Every problem with *wheel*; empty means it is publishable."""
    wheel = Path(wheel)
    problems: list[str] = []
    normalized = normalize_distribution_name(spec.distribution)
    expected_prefix = f"{normalized}-{spec.version}-"
    if wheel.suffix != ".whl":
        problems.append(f"not a wheel: {wheel.name}")
    if not wheel.name.startswith(expected_prefix):
        problems.append(f"unexpected wheel name {wheel.name!r} (want {expected_prefix}*.whl)")
    try:
        with zipfile.ZipFile(wheel) as archive:
            names = archive.namelist()
            metadata = _wheel_metadata(archive)
    except (OSError, zipfile.BadZipFile) as error:
        problems.append(f"cannot read wheel {wheel.name}: {error}")
        return problems
    bad = sorted(name for name in names if spec.forbidden_wheel.search(name))
    if bad:
        problems.append(f"forbidden wheel entries: {bad}")
    missing = [entry for entry in spec.wheel_entries() if entry not in names]
    if missing:
        problems.append(f"missing wheel entries: {missing}")
    if metadata is None:
        problems.append("wheel has no .dist-info/METADATA")
        return problems
    if metadata["name"] != spec.distribution:
        problems.append(f"METADATA Name is {metadata['name']!r}, expected {spec.distribution!r}")
    if metadata["version"] != spec.version:
        problems.append(f"METADATA Version is {metadata['version']!r}, expected {spec.version!r}")
    if (
        spec.expected_python is not None
        and str(metadata["requires_python"] or "").strip() != spec.expected_python
    ):
        problems.append(
            f"METADATA Requires-Python is {metadata['requires_python']!r}, "
            f"expected {spec.expected_python!r}"
        )
    for dependency in spec.required_dependencies:
        pattern = re.compile(rf"^{re.escape(dependency)}(?![A-Za-z0-9_.-])", re.IGNORECASE)
        if not any(pattern.match(item) for item in metadata["requires_dist"]):
            problems.append(f"METADATA does not require {dependency}")
    return problems


def _check_sdist_headers(sdist: Path) -> list[str]:
    problems: list[str] = []
    try:
        with gzip.open(sdist, "rb") as archive:
            header = archive.read(512)
    except (OSError, EOFError, zlib.error) as error:
        return [f"sdist {sdist.name} is not a readable gzip archive: {error}"]
    if len(header) < 512:
        problems.append(f"sdist {sdist.name} has a truncated tar header")
        return problems
    typeflag = header[156:157]
    magic = header[257:265]
    if magic == _GNU_TAR_MAGIC:
        problems.append(f"sdist {sdist.name} uses GNU tar headers; POSIX/pax headers are required")
    elif magic != _POSIX_TAR_MAGIC and typeflag not in _PAX_TYPEFLAGS:
        problems.append(
            f"sdist {sdist.name} does not use POSIX/pax tar headers "
            f"(magic {magic!r}, typeflag {typeflag!r})"
        )
    return problems


def check_sdist(sdist: Path, spec: DistributionSpec) -> list[str]:
    """Every problem with *sdist*; empty means it is publishable."""
    sdist = Path(sdist)
    problems: list[str] = []
    normalized = normalize_distribution_name(spec.distribution)
    expected_name = f"{normalized}-{spec.version}.tar.gz"
    if sdist.name != expected_name:
        problems.append(f"unexpected sdist name {sdist.name!r} (want {expected_name!r})")
    if spec.require_sdist_pax_headers:
        problems.extend(_check_sdist_headers(sdist))
    try:
        with tarfile.open(sdist, "r:gz") as archive:
            names = archive.getnames()
    except (OSError, EOFError, tarfile.TarError) as error:
        problems.append(f"cannot read sdist {sdist.name}: {error}")
        return problems
    if not names:
        problems.append("sdist is empty")
        return problems
    root = names[0].split("/", 1)[0]
    prefix = root + "/"
    relative = [name[len(prefix) :] for name in names if name.startswith(prefix)]
    if spec.require_sdist_single_root and any(
        name != root and not name.startswith(prefix) for name in names
    ):
        problems.append("sdist has entries outside its top-level directory")
    bad = sorted(name for name in relative if spec.forbidden_sdist.search(name))
    if bad:
        problems.append(f"forbidden sdist entries: {bad}")
    missing = [entry for entry in spec.required_sdist_entries if entry not in relative]
    if missing:
        problems.append(f"missing sdist entries: {missing}")
    return problems


def check_distributions(dist_dir: Path, spec: DistributionSpec) -> list[str]:
    """Check exactly one expected wheel (and sdist when configured) in *dist_dir*."""
    dist = Path(dist_dir)
    problems: list[str] = []
    wheels = sorted(dist.glob("*.whl"))
    if len(wheels) != 1:
        problems.append(f"expected exactly one wheel in {dist}, found {len(wheels)}")
    else:
        problems.extend(check_wheel(wheels[0], spec))
    if spec.check_sdist:
        sdists = sorted(dist.glob("*.tar.gz"))
        if len(sdists) != 1:
            problems.append(f"expected exactly one sdist in {dist}, found {len(sdists)}")
        else:
            problems.extend(check_sdist(sdists[0], spec))
    return problems


def spec_from_pyproject(
    project_dir: Path,
    *,
    package: str | None = None,
    required_wheel_entries: tuple[str, ...] = (),
    required_sdist_entries: tuple[str, ...] = ("PKG-INFO", "pyproject.toml"),
    expected_python: str | None = None,
    required_dependencies: tuple[str, ...] = (),
    require_py_typed: bool = True,
    check_sdist: bool = True,
    require_sdist_single_root: bool = True,
    require_sdist_pax_headers: bool = False,
) -> DistributionSpec:
    """Build a :class:`DistributionSpec` from a repository's pyproject.toml."""
    project_path = Path(project_dir) / "pyproject.toml"
    data = tomllib.loads(project_path.read_text(encoding="utf-8"))
    project = data.get("project")
    if not isinstance(project, Mapping):
        raise ValueError(f"{project_path} has no [project] table")
    name = project.get("name")
    version = project.get("version")
    if not isinstance(name, str) or not isinstance(version, str):
        raise ValueError(f"{project_path} needs [project] name and version")
    if expected_python is None:
        raw_python = project.get("requires-python")
        expected_python = raw_python if isinstance(raw_python, str) else None
    resolved_package = package if package is not None else normalize_distribution_name(name)
    return DistributionSpec(
        distribution=name,
        version=version,
        package=resolved_package,
        required_wheel_entries=required_wheel_entries,
        required_sdist_entries=required_sdist_entries,
        expected_python=expected_python,
        required_dependencies=required_dependencies,
        require_py_typed=require_py_typed,
        check_sdist=check_sdist,
        require_sdist_single_root=require_sdist_single_root,
        require_sdist_pax_headers=require_sdist_pax_headers,
    )


def check_wheel_main(argv: Sequence[str] | None = None) -> int:
    """CLI: inspect built distributions from a project's pyproject.toml spec."""
    parser = argparse.ArgumentParser(
        description="Inspect built wheels/sdists against pyproject.toml metadata."
    )
    parser.add_argument("--dist", type=Path, default=Path("dist"))
    parser.add_argument("--project-dir", type=Path, default=Path("."))
    parser.add_argument("--package", default=None, help="import package name")
    parser.add_argument(
        "--require-entry",
        action="append",
        default=[],
        help="required wheel entry (repeatable)",
    )
    parser.add_argument(
        "--require-sdist-entry",
        action="append",
        default=[],
        help="additional required sdist entry (repeatable)",
    )
    parser.add_argument("--no-sdist", action="store_true", help="skip sdist checks")
    parser.add_argument(
        "--allow-missing-py-typed",
        action="store_true",
        help="do not require <package>/py.typed",
    )
    parser.add_argument(
        "--require-pax-headers",
        action="store_true",
        help="require POSIX/pax tar headers in the sdist",
    )
    args = parser.parse_args(argv)
    try:
        spec = spec_from_pyproject(
            args.project_dir,
            package=args.package,
            required_wheel_entries=tuple(args.require_entry),
            required_sdist_entries=(
                "PKG-INFO",
                "pyproject.toml",
                *args.require_sdist_entry,
            ),
            require_py_typed=not args.allow_missing_py_typed,
            check_sdist=not args.no_sdist,
            require_sdist_pax_headers=args.require_pax_headers,
        )
    except (OSError, ValueError, tomllib.TOMLDecodeError) as error:
        print(f"distribution check error: {error}", file=sys.stderr)
        return 2
    problems = check_distributions(args.dist, spec)
    if problems:
        for problem in problems:
            print(f"failure: {problem}", file=sys.stderr)
        return 1
    wheel = next(Path(args.dist).glob("*.whl"))
    if spec.check_sdist:
        sdist = next(Path(args.dist).glob("*.tar.gz"))
        print(f"{wheel.name} and {sdist.name} OK")
    else:
        print(f"{wheel.name} OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(check_wheel_main())
