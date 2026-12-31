"""Generic local verification step runner.

Repositories keep their own ``COMMANDS`` table; this module supplies the
cross-platform argv runner, env-prefix parsing, and step/result types. Commands
run as argv lists with no shell, so multi-line and backslash-continued steps
behave the same on Windows and Linux. One logical line runs at a time and stops
at the first failure.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

Runner = Callable[..., subprocess.CompletedProcess[Any]]
Echo = Callable[[str], None]

_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


@dataclass(frozen=True)
class Step:
    """One local verification step; ``cwd`` is relative to the repo root."""

    name: str
    command: str
    cwd: str = ""

    @classmethod
    def from_entry(cls, entry: Sequence[str]) -> Step:
        """Build a step from a 2-tuple ``(name, command)`` or 3-tuple entry."""
        if len(entry) == 2:
            name, command = entry
            return cls(name=name, command=command)
        if len(entry) == 3:
            name, cwd, command = entry
            return cls(name=name, command=command, cwd=cwd)
        raise ValueError(f"step entry must have 2 or 3 elements, got {len(entry)}")


@dataclass(frozen=True)
class StepResult:
    """Outcome of running one :class:`Step`."""

    name: str
    returncode: int

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def parse_steps(entries: Iterable[Sequence[str]]) -> list[Step]:
    """Convert a repo-owned ``COMMANDS``-style table into :class:`Step` values."""
    return [Step.from_entry(entry) for entry in entries]


def logical_lines(command: str) -> list[str]:
    """Split a shell-ish command into logical lines.

    Backslash-newline continuations are joined first, matching the verify
    scripts' handling of wrapped CI commands. Blank lines are dropped.
    """
    joined = command.replace("\\\r\n", " ").replace("\\\n", " ")
    return [line.strip() for line in joined.splitlines() if line.strip()]


def parse_env_prefix(segment: str) -> tuple[dict[str, str], list[str]]:
    """Split leading POSIX ``KEY=value`` assignments from one command segment.

    Returns ``(env, argv)`` where ``env`` holds the leading assignments and
    ``argv`` is the remaining executable and arguments. Raises ``ValueError``
    when there is no executable left or quoting is malformed; error messages
    never interpolate the raw segment so env values stay out of logs.
    """
    try:
        tokens = shlex.split(segment)
    except ValueError as error:
        raise ValueError(f"could not parse command segment: {error}") from error
    env: dict[str, str] = {}
    index = 0
    while index < len(tokens) and _ENV_ASSIGNMENT.match(tokens[index]):
        key, value = tokens[index].split("=", 1)
        env[key] = value
        index += 1
    if index >= len(tokens):
        raise ValueError("command has no executable")
    return env, tokens[index:]


def redact_command(segment: str) -> str:
    """Render a command for logs, redacting leading env-prefix values."""
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return "<unparseable command>"
    redacted: list[str] = []
    index = 0
    while index < len(tokens) and _ENV_ASSIGNMENT.match(tokens[index]):
        key = tokens[index].split("=", 1)[0]
        redacted.append(f"{key}=***")
        index += 1
    if not redacted:
        return segment
    redacted.extend(shlex.quote(token) for token in tokens[index:])
    return " ".join(redacted)


def resolve_executable(argv: Sequence[str]) -> list[str]:
    """Resolve ``argv[0]`` through PATH (needed for Windows ``.CMD`` shims)."""
    if not argv:
        raise ValueError("cannot resolve an empty argv")
    resolved = list(argv)
    found = shutil.which(resolved[0])
    if found is not None:
        resolved[0] = found
    return resolved


def run_step(
    step: Step,
    *,
    root: Path | None = None,
    env: Mapping[str, str] | None = None,
    echo: Echo = print,
    runner: Runner | None = None,
) -> StepResult:
    """Run one step in order, stopping at its first failing logical line."""
    root_path = Path(root) if root is not None else Path.cwd()
    cwd = root_path / step.cwd if step.cwd else root_path
    base_env = dict(os.environ if env is None else env)
    run = runner or subprocess.run
    echo(f"==> {step.name}")
    for segment in logical_lines(step.command):
        prefix_env, argv = parse_env_prefix(segment)
        resolved = resolve_executable(argv)
        merged_env = {**base_env, **prefix_env}
        echo(f"$ {redact_command(segment)}  (cwd={cwd})")
        result = run(resolved, cwd=cwd, env=merged_env)
        if result.returncode != 0:
            print(
                f"FAILED ({result.returncode}): {step.name}",
                file=sys.stderr,
                flush=True,
            )
            return StepResult(name=step.name, returncode=result.returncode)
    return StepResult(name=step.name, returncode=0)


def run_steps(
    steps: Iterable[Step],
    *,
    root: Path | None = None,
    env: Mapping[str, str] | None = None,
    echo: Echo = print,
    runner: Runner | None = None,
    stop_on_failure: bool = True,
) -> list[StepResult]:
    """Run steps in order, optionally stopping at the first failed result."""
    results: list[StepResult] = []
    for step in steps:
        result = run_step(step, root=root, env=env, echo=echo, runner=runner)
        results.append(result)
        if stop_on_failure and not result.ok:
            break
    return results
