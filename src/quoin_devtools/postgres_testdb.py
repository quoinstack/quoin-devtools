"""Throwaway PostgreSQL test database provisioning.

Provides digest-pinned image helpers and a context manager that yields a
disposable PostgreSQL database, preferring a configured environment URL and
otherwise running a Docker container on a loopback-assigned port.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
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
    # Late lookup preserves monkeypatching of
    # quoin_devtools.verify.{docker_command,docker_available}.
    from quoin_devtools import verify as _verify

    docker_executable = docker if docker is not None else _verify.docker_command()
    if docker_executable is None or not _verify.docker_available(docker_executable, runner=runner):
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
