"""Deterministic OpenAPI wire-model codegen helpers.

This module is internal to :mod:`quoin_devtools.client`; the public names are
re-exported from that facade for stable imports.
"""

from __future__ import annotations

import argparse
import ast
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
    # Resolve through the public facade so tests can monkeypatch
    # client.render_generated.
    from quoin_devtools import client as _client

    target = _resolve_output(
        config, Path(output) if output is not None else Path(config.output_path)
    )
    if not target.is_file():
        return False
    with tempfile.TemporaryDirectory() as directory:
        candidate = Path(directory) / target.name
        _client.render_generated(config, candidate, runner=runner)
        return _normalized_bytes(candidate.read_bytes()) == _normalized_bytes(target.read_bytes())


def codegen_main(
    config: CodegenConfig,
    argv: Sequence[str] | None = None,
) -> int:
    """Standard ``--output`` / ``--check`` CLI for a repo's codegen script."""
    # Resolve through the public facade so tests can monkeypatch
    # client.render_generated / client.is_generated_current.
    from quoin_devtools import client as _client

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
        if not _client.is_generated_current(config, args.output):
            print(
                f"{args.output} is stale (regenerate with the repository's generate_models script)",
                file=sys.stderr,
            )
            return 1
        print(f"{args.output} is current.")
        return 0
    _client.render_generated(config, args.output)
    print(f"generated {args.output}")
    return 0
