"""Helpers for local CI verify scripts.

Repositories keep their own ``COMMANDS`` table; this module supplies the
cross-platform argv runner, env-prefix parsing, step/result types and a
digest-pinned throwaway PostgreSQL container context manager. Commands run as
argv lists with no shell, so multi-line and backslash-continued steps behave the
same on Windows and Linux. One logical line runs at a time and stops at the
first failure.

This module is a stable facade; runner and PostgreSQL provisioning
implementations live in :mod:`quoin_devtools.verify_runner` and
:mod:`quoin_devtools.postgres_testdb`.
"""

from __future__ import annotations

import shutil

from quoin_devtools.postgres_testdb import (
    POSTGRES_IMAGE_PATTERN,
    Echo,
    PostgresDatabase,
    Runner,
    docker_available,
    docker_command,
    extract_postgres_image,
    mapped_port,
    postgres_database,
    read_postgres_image,
    validate_digest_pinned_image,
    wait_until_ready,
)
from quoin_devtools.verify_runner import (
    Step,
    StepResult,
    logical_lines,
    parse_env_prefix,
    parse_steps,
    redact_command,
    resolve_executable,
    run_step,
    run_steps,
)

__all__ = [
    "Echo",
    "POSTGRES_IMAGE_PATTERN",
    "PostgresDatabase",
    "Runner",
    "Step",
    "StepResult",
    "docker_available",
    "docker_command",
    "extract_postgres_image",
    "logical_lines",
    "mapped_port",
    "parse_env_prefix",
    "parse_steps",
    "postgres_database",
    "read_postgres_image",
    "redact_command",
    "resolve_executable",
    "run_step",
    "run_steps",
    "validate_digest_pinned_image",
    "wait_until_ready",
]

# Exposed for compatibility with tests/consumers that patch module attributes.
shutil = shutil

if __name__ == "__main__":
    raise SystemExit("quoin_devtools.verify is a helper module; import it from verify.py")
