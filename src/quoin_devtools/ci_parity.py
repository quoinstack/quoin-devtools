"""Mechanical CI parity between workflow run steps and a local verify table.

The helper parses ``run:`` values (inline and ``|``/``>`` block scalars) and
``working-directory:`` from one or more GitHub Actions workflow files, extracts
the ``COMMANDS`` table from a local verify script with :mod:`ast` (without
importing it), and compares the normalized sets. Repo-specific command lists
stay in each repository; only the parsing, comparison, formatting and pytest
assertion helper live here.

Usage::

    quoin-ci-parity --verify tools/verify.py .github/workflows/ci.yml

or from a pytest test::

    from quoin_devtools.ci_parity import assert_ci_parity

    def test_parity() -> None:
        assert_ci_parity(WORKFLOWS, VERIFY_PATH)
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

_DASH_LINE = re.compile(r"^(?P<indent>[ ]*)-(?:(?P<space>[ ]+)(?P<rest>\S.*))?[ ]*$")
_KEY_LINE = re.compile(r"^(?P<key>[A-Za-z0-9_-]+):(?:[ ]+(?P<value>.*))?$")
_WORKDIR_LINE = re.compile(r"^[ ]*working-directory:[ ]*(?P<value>.*?)[ ]*$")
_JOB_LINE = re.compile(r"^  (?P<name>[A-Za-z0-9_-]+):[ ]*$")
_JOBS_LINE = re.compile(r"^jobs:[ \t]*(?:#.*)?$")
_STEPS_LINE = re.compile(r"^steps:[ \t]*(?:#.*)?$")
_BLOCK_HEADER = re.compile(r"^(?P<style>[|>])(?P<mods>[0-9+-]*)(?:[ \t]+#.*)?$")
_SINGLE_QUOTED = re.compile(r"^'(?P<value>(?:[^']|'')*)'(?:[ \t]+#.*)?$")


@dataclass(frozen=True)
class WorkflowStep:
    """One run step (or local COMMANDS entry): cwd relative to repo root."""

    cwd: str
    command: str
    name: str | None = None
    job: str | None = None


@dataclass(frozen=True)
class ParityReport:
    """Commands missing from either side of the comparison."""

    missing_in_workflow: tuple[WorkflowStep, ...]
    missing_in_verify: tuple[WorkflowStep, ...]
    include_cwd: bool = True
    required_problems: tuple[str, ...] = ()
    verify_label: str = "verify script"
    workflow_label: str = "workflow"

    @property
    def ok(self) -> bool:
        return not (self.missing_in_workflow or self.missing_in_verify or self.required_problems)

    def problems(self) -> list[str]:
        """Human-readable drift reports, one entry per non-empty category."""
        problems: list[str] = []
        for label, missing in (
            (
                f"in {self.verify_label} but missing from {self.workflow_label}",
                self.missing_in_workflow,
            ),
            (
                f"in {self.workflow_label} but missing from {self.verify_label}",
                self.missing_in_verify,
            ),
        ):
            if missing:
                lines = "\n".join(
                    _format_step(step, include_cwd=self.include_cwd) for step in missing
                )
                problems.append(f"{label}:\n{lines}")
        if self.required_problems:
            problems.append("required gates missing:\n" + "\n".join(self.required_problems))
        return problems

    def format(self) -> str:
        return "CI/verify command drift:\n" + "\n".join(self.problems()) if not self.ok else ""


def _format_step(step: WorkflowStep, *, include_cwd: bool) -> str:
    if include_cwd:
        return f"{normalize_cwd(step.cwd) or '.'}: {step.command}"
    return step.command


def normalize_command(text: str) -> str:
    """Collapse all whitespace runs (including multiline indentation)."""
    return " ".join(text.split())


def normalize_cwd(text: str) -> str:
    """Normalize a working-directory spelling to a relative POSIX path."""
    cwd = text.strip().strip("'\"").replace("\\", "/")
    while cwd.startswith("./"):
        cwd = cwd[2:]
    cwd = cwd.rstrip("/")
    return "" if cwd == "." else cwd


def _parse_inline_scalar(raw: str) -> str:
    """Parse a YAML inline scalar, stripping matching quotes and comments."""
    value = raw.strip()
    if not value:
        return ""
    if value.startswith("'"):
        match = _SINGLE_QUOTED.match(value)
        if match is not None:
            return match.group("value").replace("''", "'")
    if value.startswith('"'):
        escaped = False
        for index in range(1, len(value)):
            character = value[index]
            if escaped:
                escaped = False
                continue
            if character == "\\":
                escaped = True
                continue
            if character == '"':
                remainder = value[index + 1 :].strip()
                if remainder and not remainder.startswith("#"):
                    break
                literal = value[: index + 1]
                try:
                    decoded = json.loads(literal)
                except json.JSONDecodeError:
                    decoded = literal[1:-1]
                return decoded if isinstance(decoded, str) else literal[1:-1]
        return value
    return re.sub(r"[ \t]+#.*$", "", value).rstrip()


def _block_scalar(
    lines: list[str],
    start: int,
    parent_indent: int,
    indicator: str | None = None,
) -> tuple[str, int]:
    collected: list[str] = []
    block_indent = parent_indent + int(indicator) if indicator is not None else None
    index = start
    while index < len(lines):
        raw = lines[index]
        if not raw.strip():
            collected.append("")
            index += 1
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent <= parent_indent:
            break
        if block_indent is None:
            block_indent = indent
        if indent >= block_indent:
            collected.append(raw[block_indent:])
        else:
            collected.append(raw.strip())
        index += 1
    while collected and not collected[-1]:
        collected.pop()
    return "\n".join(collected), index


def _parse_step_block(block: list[str]) -> WorkflowStep | None:
    """Extract (cwd, command, name) from any YAML step mapping block."""
    item = _DASH_LINE.match(block[0])
    if item is None:
        return None
    dash_indent = len(item.group("indent"))
    rest = item.group("rest")
    if rest is not None:
        space = item.group("space") or " "
        key_column = dash_indent + 1 + len(space)
        normalized = [" " * key_column + rest, *block[1:]]
    else:
        normalized = block[1:]
        key_column = None
        for candidate in normalized:
            if not candidate.strip():
                continue
            indent = len(candidate) - len(candidate.lstrip(" "))
            if indent <= dash_indent:
                return None
            key_column = indent
            break
        if key_column is None:
            return None
    cwd = ""
    command: str | None = None
    name: str | None = None
    index = 0
    while index < len(normalized):
        line = normalized[index]
        if not line.strip():
            index += 1
            continue
        column = len(line) - len(line.lstrip(" "))
        if column != key_column:
            index += 1
            continue
        match = _KEY_LINE.match(line[key_column:].rstrip())
        if match is None:
            index += 1
            continue
        key = match.group("key")
        raw_value = match.group("value")
        if key == "run":
            if raw_value is None:
                command, index = _block_scalar(normalized, index + 1, key_column)
            else:
                value = raw_value.strip()
                header = _BLOCK_HEADER.match(value)
                if header is not None:
                    mods = header.group("mods") or ""
                    indicator = next((character for character in mods if character.isdigit()), None)
                    command, index = _block_scalar(normalized, index + 1, key_column, indicator)
                else:
                    command = _parse_inline_scalar(raw_value)
                    index += 1
        elif key == "working-directory":
            if raw_value is not None:
                cwd = normalize_cwd(_parse_inline_scalar(raw_value))
            index += 1
        elif key == "name":
            if raw_value is not None:
                parsed_name = _parse_inline_scalar(raw_value)
                if parsed_name:
                    name = parsed_name
            index += 1
        else:
            index += 1
    if command is None or not command.strip():
        return None
    return WorkflowStep(cwd=cwd, command=command, name=name)


def _default_workdirs(lines: list[str]) -> tuple[str, dict[str, str]]:
    """Collect workflow/job-level ``defaults.run.working-directory`` values."""
    workflow_default = ""
    job_defaults: dict[str, str] = {}
    in_jobs = False
    job: str | None = None
    defaults_indent: int | None = None
    run_indent: int | None = None
    for line in lines:
        if _JOBS_LINE.match(line):
            in_jobs = True
            job = None
            defaults_indent = None
            run_indent = None
            continue
        if in_jobs and line and not line.startswith(" "):
            in_jobs = False
            defaults_indent = None
            run_indent = None
        if in_jobs:
            job_match = _JOB_LINE.match(line)
            if job_match is not None:
                job = job_match.group("name")
                defaults_indent = None
                run_indent = None
                continue
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        if defaults_indent is not None and indent <= defaults_indent:
            defaults_indent = None
            run_indent = None
        stripped = line.strip()
        if defaults_indent is None and stripped == "defaults:":
            defaults_indent = indent
            run_indent = None
        elif defaults_indent is not None:
            if stripped == "run:" and run_indent is None:
                run_indent = indent
            elif run_indent is not None and indent > run_indent:
                match = _WORKDIR_LINE.match(line)
                if match is not None:
                    value = normalize_cwd(_parse_inline_scalar(match.group("value")))
                    if in_jobs and job is not None:
                        job_defaults[job] = value
                    else:
                        workflow_default = value
            elif run_indent is not None and indent <= run_indent:
                run_indent = None
    return workflow_default, job_defaults


def parse_workflow_steps(text: str) -> list[WorkflowStep]:
    """Parse every run step in a workflow file, in file order.

    Handles any step mapping key order (including ``id``, ``if``, ``env``,
    ``shell``, ``timeout-minutes`` first or a bare ``-``), inline and block
    scalar ``run:`` values with scalar indicators/comments, quoted inline
    scalars, per-step ``working-directory:`` and workflow/job-level
    ``defaults.run.working-directory``. A step's explicit working-directory
    overrides its job default.
    """
    lines = text.splitlines()
    workflow_default, job_defaults = _default_workdirs(lines)
    steps: list[WorkflowStep] = []
    in_jobs = False
    job: str | None = None
    steps_indent: int | None = None
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        indent = len(line) - len(line.lstrip(" ")) if stripped else 0
        if _JOBS_LINE.match(line):
            in_jobs = True
            job = None
            steps_indent = None
            index += 1
            continue
        if in_jobs and line and not line.startswith(" "):
            in_jobs = False
            steps_indent = None
        if in_jobs:
            job_match = _JOB_LINE.match(line)
            if job_match is not None:
                job = job_match.group("name")
                steps_indent = None
                index += 1
                continue
            if _STEPS_LINE.match(stripped):
                steps_indent = indent
                index += 1
                continue
            if steps_indent is not None and stripped and indent <= steps_indent:
                steps_indent = None
        item = _DASH_LINE.match(line)
        if item is None or steps_indent is None:
            index += 1
            continue
        dash_indent = len(item.group("indent"))
        if dash_indent <= steps_indent:
            index += 1
            continue
        block = [line]
        cursor = index + 1
        while cursor < len(lines):
            raw = lines[cursor]
            if not raw.strip():
                block.append(raw)
                cursor += 1
                continue
            current_indent = len(raw) - len(raw.lstrip(" "))
            if current_indent <= dash_indent:
                break
            block.append(raw)
            cursor += 1
        parsed = _parse_step_block(block)
        if parsed is not None:
            default_cwd = (
                job_defaults.get(job or "", workflow_default) if in_jobs else workflow_default
            )
            steps.append(
                WorkflowStep(
                    cwd=parsed.cwd or default_cwd,
                    command=parsed.command,
                    name=parsed.name,
                    job=job,
                )
            )
        index = cursor
    return steps


def parse_workflow_commands(text: str) -> list[str]:
    """Just the run command strings in workflow file order."""
    return [step.command for step in parse_workflow_steps(text)]


def _string_constants(node: ast.Tuple | ast.List) -> list[str]:
    values: list[str] = []
    for element in node.elts:
        if isinstance(element, ast.Constant) and isinstance(element.value, str):
            values.append(element.value)
    return values


def extract_commands_ast(source: str, *, variable: str = "COMMANDS") -> list[WorkflowStep]:
    """Extract the local ``COMMANDS`` table from Python source without importing it.

    Entries are 2-tuples ``(name, command)`` or 3-tuples
    ``(name, cwd, command)``; the command is always the last string element.
    Entries whose last element is not a string constant are ignored, matching
    the reference verify scripts.
    """
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        else:
            continue
        if not any(isinstance(target, ast.Name) and target.id == variable for target in targets):
            continue
        value = node.value
        if not isinstance(value, (ast.List, ast.Tuple)):
            continue
        steps: list[WorkflowStep] = []
        for entry in value.elts:
            if not isinstance(entry, (ast.Tuple, ast.List)) or not entry.elts:
                continue
            last = entry.elts[-1]
            if not (isinstance(last, ast.Constant) and isinstance(last.value, str)):
                continue
            strings = _string_constants(entry)
            if len(entry.elts) >= 3:
                middle = entry.elts[1]
                cwd = (
                    normalize_cwd(middle.value)
                    if isinstance(middle, ast.Constant) and isinstance(middle.value, str)
                    else ""
                )
                name = (
                    entry.elts[0].value
                    if isinstance(entry.elts[0], ast.Constant)
                    and isinstance(entry.elts[0].value, str)
                    else None
                )
            else:
                cwd = ""
                name = strings[0] if strings[:-1] else None
            steps.append(WorkflowStep(cwd=cwd, command=last.value, name=name))
        return steps
    raise ValueError(f"no {variable} table found in source")


def _step_key(step: WorkflowStep, *, include_cwd: bool) -> tuple[str, str]:
    cwd = normalize_cwd(step.cwd) if include_cwd else ""
    return cwd, normalize_command(step.command)


def _missing(
    steps: Sequence[WorkflowStep], available: set[tuple[str, str]], *, include_cwd: bool
) -> list[WorkflowStep]:
    return [step for step in steps if _step_key(step, include_cwd=include_cwd) not in available]


def missing_required(commands: Iterable[str], required: Iterable[str]) -> list[str]:
    """Required commands absent after whitespace normalization."""
    available = {normalize_command(command) for command in commands}
    return [gate for gate in required if normalize_command(gate) not in available]


def compare_steps(
    workflow_steps: Sequence[WorkflowStep],
    verify_steps: Sequence[WorkflowStep],
    *,
    include_cwd: bool = True,
    required: Sequence[str] = (),
    verify_label: str = "verify script",
    workflow_label: str = "workflow",
) -> ParityReport:
    """Compare normalized step sets in both directions."""
    workflow_keys = {_step_key(step, include_cwd=include_cwd) for step in workflow_steps}
    verify_keys = {_step_key(step, include_cwd=include_cwd) for step in verify_steps}
    required_problems: list[str] = []
    for label, steps in ((verify_label, verify_steps), (workflow_label, workflow_steps)):
        missing = missing_required((step.command for step in steps), required)
        if missing:
            required_problems.append(f"{label}: " + ", ".join(missing))
    return ParityReport(
        missing_in_workflow=tuple(_missing(verify_steps, workflow_keys, include_cwd=include_cwd)),
        missing_in_verify=tuple(_missing(workflow_steps, verify_keys, include_cwd=include_cwd)),
        include_cwd=include_cwd,
        required_problems=tuple(required_problems),
        verify_label=verify_label,
        workflow_label=workflow_label,
    )


def check_ci_parity(
    workflow_paths: Iterable[Path],
    verify_path: Path,
    *,
    variable: str = "COMMANDS",
    include_cwd: bool = True,
    required: Sequence[str] = (),
    exclude_names: Sequence[str] = (),
) -> ParityReport:
    """Read workflows and the verify script and return the parity report.

    ``exclude_names`` drops workflow steps whose ``name:`` is listed, for
    per-repo CI-only steps that cannot be mirrored locally.
    """
    workflow_paths = [Path(path) for path in workflow_paths]
    excluded = set(exclude_names)
    workflow_steps: list[WorkflowStep] = []
    for path in workflow_paths:
        workflow_steps.extend(
            step
            for step in parse_workflow_steps(path.read_text(encoding="utf-8"))
            if step.name not in excluded
        )
    verify_text = Path(verify_path).read_text(encoding="utf-8")
    verify_steps = extract_commands_ast(verify_text, variable=variable)
    workflow_label = (
        workflow_paths[0].name
        if len(workflow_paths) == 1
        else ", ".join(path.name for path in workflow_paths) or "workflow"
    )
    return compare_steps(
        workflow_steps,
        verify_steps,
        include_cwd=include_cwd,
        required=required,
        verify_label=Path(verify_path).as_posix(),
        workflow_label=workflow_label,
    )


def assert_ci_parity(
    workflow_paths: Iterable[Path],
    verify_path: Path,
    *,
    variable: str = "COMMANDS",
    include_cwd: bool = True,
    required: Sequence[str] = (),
    exclude_names: Sequence[str] = (),
) -> ParityReport:
    """Pytest-friendly assertion: raise AssertionError with the drift report."""
    report = check_ci_parity(
        workflow_paths,
        verify_path,
        variable=variable,
        include_cwd=include_cwd,
        required=required,
        exclude_names=exclude_names,
    )
    if not report.ok:
        raise AssertionError(report.format())
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare GitHub workflow run steps with a local verify COMMANDS table."
    )
    parser.add_argument(
        "workflows",
        nargs="*",
        type=Path,
        help="workflow YAML files (default: .github/workflows/*.yml|yaml)",
    )
    parser.add_argument(
        "--verify",
        type=Path,
        default=Path("tools/verify.py"),
        help="Python file containing the COMMANDS table (default: tools/verify.py)",
    )
    parser.add_argument("--variable", default="COMMANDS", help="table variable name")
    parser.add_argument(
        "--ignore-cwd",
        action="store_true",
        help="compare command strings only, ignoring working-directory",
    )
    parser.add_argument(
        "--required",
        action="append",
        default=[],
        help="command that must appear on both sides (repeatable)",
    )
    parser.add_argument(
        "--exclude-name",
        action="append",
        default=[],
        help="workflow step name to skip, e.g. a CI-only step (repeatable)",
    )
    args = parser.parse_args(argv)
    workflows = list(args.workflows)
    if not workflows:
        directory = Path(".github") / "workflows"
        if directory.is_dir():
            workflows = sorted([*directory.glob("*.yml"), *directory.glob("*.yaml")])
    if not workflows:
        print("ci-parity: no workflow files found", file=sys.stderr)
        return 2
    try:
        report = check_ci_parity(
            workflows,
            args.verify,
            variable=args.variable,
            include_cwd=not args.ignore_cwd,
            required=args.required,
            exclude_names=args.exclude_name,
        )
    except (OSError, SyntaxError, ValueError) as error:
        print(f"ci-parity: {error}", file=sys.stderr)
        return 2
    if not report.ok:
        print(report.format(), file=sys.stderr)
        return 1
    print(f"ci-parity: OK ({sum(1 for _ in workflows)} workflow file(s), {args.verify})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
