"""Optional pytest wrappers around the database-safety helpers.

Importing ``quoin_devtools`` never imports this module or pytest. Repositories
using pytest install the ``pytest`` extra (or already have pytest in their dev
group) and import these helpers from their conftest.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

import pytest

from quoin_devtools.testing import (
    DEFAULT_TEST_DATABASE_MARKER,
    DatabaseNameMatch,
    DestructiveDatabaseError,
    database_name_from_url,
    ensure_destructive_database_url,
    normalize_postgres_url,
)


def require_test_database_url(
    env_var: str,
    *,
    driver: str | None = None,
    replace_driver: bool = False,
    environ: Mapping[str, str] | None = None,
    missing_message: str | None = None,
) -> str:
    """Return the configured PostgreSQL URL, normalised, or raise UsageError."""
    env = os.environ if environ is None else environ
    raw = env.get(env_var, "").strip()
    if not raw:
        message = missing_message or (
            f"{env_var} is not set. Point it at an empty PostgreSQL database."
        )
        raise pytest.UsageError(message)
    try:
        return normalize_postgres_url(
            raw,
            driver=driver,
            replace_driver=replace_driver,
            label=env_var,
        )
    except ValueError as error:
        raise pytest.UsageError(str(error)) from error


def require_destructive_database_url(
    env_var: str,
    *,
    override_env: str,
    marker: str = DEFAULT_TEST_DATABASE_MARKER,
    match: DatabaseNameMatch = "contains",
    override_value: str = "1",
    driver: str | None = None,
    replace_driver: bool = False,
    environ: Mapping[str, str] | None = None,
    missing_message: str | None = None,
    error_context: str = "the test suite truncates every table",
) -> str:
    """Configured PostgreSQL URL guarded for destructive test fixtures."""
    env = os.environ if environ is None else environ
    url = require_test_database_url(
        env_var,
        driver=driver,
        replace_driver=replace_driver,
        environ=env,
        missing_message=missing_message,
    )
    try:
        ensure_destructive_database_url(
            url,
            override_env=override_env,
            marker=marker,
            match=match,
            override_value=override_value,
            environ=env,
            label=env_var,
            error_context=error_context,
        )
    except DestructiveDatabaseError as error:
        raise pytest.UsageError(str(error)) from error
    return url


def destructive_database_guard(
    url: str,
    *,
    override_env: str,
    marker: str = DEFAULT_TEST_DATABASE_MARKER,
    match: DatabaseNameMatch = "contains",
    override_value: str = "1",
    environ: Mapping[str, str] | None = None,
    error_context: str = "the test suite truncates every table",
) -> str:
    """Guard an already-configured URL, converting failures to pytest UsageError."""
    env = os.environ if environ is None else environ
    try:
        return ensure_destructive_database_url(
            url,
            override_env=override_env,
            marker=marker,
            match=match,
            override_value=override_value,
            environ=env,
            error_context=error_context,
        )
    except (DestructiveDatabaseError, ValueError) as error:
        raise pytest.UsageError(str(error)) from error


def database_name(url: str) -> str:
    """Convenience re-export for conftest guards."""
    return database_name_from_url(url)
