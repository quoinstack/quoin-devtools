"""Helpers for local CI verify scripts.

Repositories keep their own ``COMMANDS`` table; this module supplies the
cross-platform argv runner, env-prefix parsing, step/result types and a
digest-pinned throwaway PostgreSQL container context manager. Commands run as
argv lists with no shell, so multi-line and backslash-continued steps behave the
same on Windows and Linux. One logical line runs at a time and stops at the
first failure.
"""

from __future__ import annotations

import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse

from quoin_devtools.testing import normalize_postgres_url

Runner = Callable[..., subprocess.CompletedProcess[Any]]
Echo = Callable[[str], None]

POSTGRES_IMAGE_PATTERN = re.compile(
    r"^\s*image:\s*(postgres:[\w.-]+@sha256:[0-9a-f]{64})\s*$", re.MULTILINE
)
_DIGEST_PINNED_POSTGRES = re.compile(r"^postgres:[\w.-]+@sha256:[0-9a-f]{64}$")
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


def extract_postgres_image(text: str) -> str:
    """Return the digest-pinned ``postgres`` image from compose/CI YAML text."""
    match = POSTGRES_IMAGE_PATTERN.search(text)
    if match is None:
        raise ValueError("no digest-pinned postgres image found")
    return match.group(1)


def read_postgres_image(path: Path) -> str:
    """Read the digest-pinned Postgres image from *path*."""
    return extract_postgres_image(Path(path).read_text(encoding="utf-8"))


def validate_digest_pinned_image(image: str) -> str:
    """Reject an image reference that is not a digest-pinned ``postgres`` image."""
    if not _DIGEST_PINNED_POSTGRES.match(image.strip()):
        raise ValueError(
            f"PostgreSQL image must be digest-pinned like "
            f"'postgres:19-alpine@sha256:<64 hex>', got {image!r}"
        )
    return image.strip()


def docker_command() -> str | None:
    """Absolute path to Docker on PATH, or ``None``."""
    return shutil.which("docker")


def docker_available(docker: str | None = None, *, runner: Runner | None = None) -> bool:
    """Whether Docker is installed and its daemon responds to ``docker info``."""
    executable = docker if docker is not None else docker_command()
    if executable is None:
        return False
    run = runner or subprocess.run
    result = run([executable, "info"], capture_output=True)
    return result.returncode == 0


def mapped_port(
    docker: str,
    container: str,
    *,
    container_port: int = 5432,
    attempts: int = 20,
    runner: Runner | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Discover the host port Docker mapped to *container_port*."""
    run = runner or subprocess.run
    for _ in range(attempts):
        result = run(
            [docker, "port", container, f"{container_port}/tcp"],
            capture_output=True,
            text=True,
        )
        mapping = (result.stdout or "").strip().splitlines()
        if result.returncode == 0 and mapping:
            return int(mapping[-1].rsplit(":", 1)[1])
        sleep(0.25)
    raise RuntimeError(f"could not determine the host port of container {container}")


def wait_until_ready(
    docker: str,
    container: str,
    *,
    user: str,
    database: str,
    timeout: float = 90.0,
    runner: Runner | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Wait until ``pg_isready`` succeeds; fail fast if the container exits."""
    run = runner or subprocess.run
    deadline = clock() + timeout
    while clock() < deadline:
        ready = run(
            [docker, "exec", container, "pg_isready", "-U", user, "-d", database],
            capture_output=True,
            text=True,
        )
        if ready.returncode == 0:
            return
        state = run(
            [docker, "inspect", "--format", "{{.State.Running}}", container],
            capture_output=True,
            text=True,
        )
        if (state.stdout or "").strip() != "true":
            logs = run(
                [docker, "logs", "--tail", "30", container],
                capture_output=True,
                text=True,
            )
            output = f"{logs.stdout or ''}{logs.stderr or ''}".strip()
            raise RuntimeError("the test database container exited before it was ready:\n" + output)
        sleep(0.5)
    raise RuntimeError(f"the test database did not become ready within {timeout}s")


@dataclass(frozen=True)
class PostgresDatabase:
    """Connection details for a PostgreSQL test database (password hidden)."""

    host: str
    port: int
    user: str
    database: str
    password: str = field(repr=False, default="")
    scheme: str = "postgresql"
    query: str = ""
    configured_url: str | None = field(repr=False, default=None)

    @classmethod
    def from_url(cls, url: str) -> PostgresDatabase:
        raw = url.strip()
        try:
            normalized = normalize_postgres_url(raw, label="database URL")
        except ValueError as error:
            raise ValueError(str(error)) from None
        parsed = urlparse(normalized)
        try:
            port = parsed.port or 5432
        except ValueError:
            raise ValueError("invalid PostgreSQL URL port") from None
        return cls(
            host=parsed.hostname or "127.0.0.1",
            port=port,
            user=unquote(parsed.username or ""),
            password=unquote(parsed.password or ""),
            database=unquote((parsed.path or "").lstrip("/")),
            scheme=parsed.scheme,
            query=parsed.query,
            configured_url=raw,
        )

    @property
    def url(self) -> str:
        if self.configured_url is not None:
            return self.configured_url
        auth = quote(self.user, safe="")
        if self.password:
            auth += ":" + quote(self.password, safe="")
        authority = f"{auth}@{self.host}:{self.port}" if auth else f"{self.host}:{self.port}"
        url = f"{self.scheme}://{authority}/{quote(self.database, safe='')}"
        if self.query:
            url += f"?{self.query}"
        return url


def _database_unavailable_message(
    *,
    purpose: str,
    env_var: str | None,
    image: str,
    scheme: str,
    user: str,
    host: str,
    database: str,
    example_url: str | None,
) -> str:
    example = example_url or f"{scheme}://{user}:{user}@{host}:5432/{database}"
    if env_var:
        lead = f"{env_var} is not set and Docker is not available."
    else:
        lead = "Docker is not available."
    return (
        f"Cannot run the {purpose}: {lead}\n\n"
        f"Start Docker (this helper provisions a throwaway {image} container), or "
        f"set {env_var or 'a PostgreSQL URL'} to an empty PostgreSQL database, for example:\n"
        f"  {example}"
    )


@contextmanager
def postgres_database(
    image: str,
    *,
    user: str = "postgres",
    database: str = "postgres_test",
    scheme: str = "postgresql",
    env_var: str | None = None,
    host: str = "127.0.0.1",
    container_prefix: str = "quoin-test-postgres",
    ready_timeout: float = 90.0,
    purpose: str = "test suite",
    example_url: str | None = None,
    docker: str | None = None,
    runner: Runner | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    echo: Echo = print,
) -> Iterator[PostgresDatabase]:
    """Yield a PostgreSQL test database, provisioning a throwaway container if needed.

    If *env_var* is set in the environment its value is used as-is. Otherwise a
    digest-pinned throwaway container runs on a Docker-assigned loopback port,
    is waited on with ``pg_isready``, and is always removed afterwards. No
    Docker and no configured URL raises ``RuntimeError`` with instructions.
    """
    if env_var:
        configured = os.environ.get(env_var, "").strip()
        if configured:
            echo(f"==> Test database: using {env_var} from the environment")
            yield PostgresDatabase.from_url(configured)
            return

    image = validate_digest_pinned_image(image)
    run = runner or subprocess.run
    docker_executable = docker if docker is not None else docker_command()
    if docker_executable is None or not docker_available(docker_executable, runner=runner):
        raise RuntimeError(
            _database_unavailable_message(
                purpose=purpose,
                env_var=env_var,
                image=image,
                scheme=scheme,
                user=user,
                host=host,
                database=database,
                example_url=example_url,
            )
        )

    container = f"{container_prefix}-{secrets.token_hex(4)}"
    password = secrets.token_urlsafe(18)
    echo(f"==> Test database: starting a throwaway {image}")
    started = run(
        [
            docker_executable,
            "run",
            "--detach",
            "--rm",
            "--name",
            container,
            "--env",
            f"POSTGRES_USER={user}",
            "--env",
            "POSTGRES_PASSWORD",
            "--env",
            f"POSTGRES_DB={database}",
            "--publish",
            "127.0.0.1::5432",
            image,
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "POSTGRES_PASSWORD": password},
    )
    if started.returncode != 0:
        raise RuntimeError(
            "could not start the test database container:\n" + (started.stderr or "").strip()
        )
    try:
        port = mapped_port(docker_executable, container, runner=runner, sleep=sleep)
        wait_until_ready(
            docker_executable,
            container,
            user=user,
            database=database,
            timeout=ready_timeout,
            runner=runner,
            sleep=sleep,
            clock=clock,
        )
        echo(f"==> Test database: ready on 127.0.0.1:{port}")
        yield PostgresDatabase(
            host=host,
            port=port,
            user=user,
            database=database,
            password=password,
            scheme=scheme,
        )
    finally:
        echo(f"==> Test database: removing container {container}")
        run([docker_executable, "rm", "--force", container], capture_output=True)


if __name__ == "__main__":
    raise SystemExit("quoin_devtools.verify is a helper module; import it from verify.py")
