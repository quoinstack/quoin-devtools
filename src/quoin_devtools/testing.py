"""Database-safety helpers for tests, with no pytest runtime dependency.

The destructive-fixture guard refuses to truncate or drop objects in a
database whose name is not obviously disposable (by default must contain
``_test``) unless an explicit override environment variable is set. URL
normalization and SQLAlchemy-table-aware TRUNCATE SQL building live here too;
pytest-specific wrappers live in :mod:`quoin_devtools.pytest_helpers`.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from typing import Literal
from urllib.parse import unquote, urlparse

DatabaseNameMatch = Literal["contains", "endswith"]
DEFAULT_TEST_DATABASE_MARKER = "_test"
_POSTGRES_DRIVER_SCHEME = re.compile(r"^postgresql\+[A-Za-z0-9][A-Za-z0-9_.-]*$")


class DestructiveDatabaseError(ValueError):
    """Raised when a destructive test fixture targets a non-disposable DB."""


def normalize_postgres_url(
    url: str,
    *,
    driver: str | None = None,
    replace_driver: bool = False,
    label: str = "database URL",
) -> str:
    """Normalize a PostgreSQL URL and reject non-PostgreSQL schemes.

    Bare ``postgres://`` becomes ``postgresql://``; when *driver* is given
    (for example ``"asyncpg"``), bare URLs get ``postgresql+asyncpg://``.
    Existing explicit driver spellings are preserved unless *replace_driver*
    is true.
    """
    raw = url.strip()
    if not raw:
        raise ValueError(f"{label} is empty")
    scheme, separator, rest = raw.partition("://")
    if not separator:
        raise ValueError(f"{label} is not a PostgreSQL URL")
    lowered = scheme.lower()
    if lowered in {"postgres", "postgresql"}:
        base = "postgresql"
        explicit_driver = False
    elif _POSTGRES_DRIVER_SCHEME.match(lowered):
        base = lowered
        explicit_driver = True
    else:
        raise ValueError(
            f"{label} must be a PostgreSQL URL; PostgreSQL is the only supported database"
        )
    if driver is not None:
        suffix = driver.strip()
        if suffix.lower().startswith("postgresql+"):
            suffix = suffix[len("postgresql+") :]
        if not suffix:
            raise ValueError(f"{label}: driver must not be empty")
        if not _POSTGRES_DRIVER_SCHEME.match(f"postgresql+{suffix}"):
            raise ValueError(f"{label}: driver must be a valid postgresql+<driver> scheme name")
        if not explicit_driver or replace_driver:
            base = f"postgresql+{suffix}"
    return f"{base}://{rest}"


def database_name_from_url(url: str) -> str:
    """The database name component of a PostgreSQL URL (percent-decoded)."""
    parsed = urlparse(url.strip())
    return unquote((parsed.path or "").lstrip("/"))


def destructive_database_allowed(
    database_name: str,
    *,
    override_env: str,
    marker: str = DEFAULT_TEST_DATABASE_MARKER,
    match: DatabaseNameMatch = "contains",
    override_value: str = "1",
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Whether destructive fixtures may touch *database_name*."""
    if not marker:
        raise ValueError("destructive database marker must not be empty")
    env = os.environ if environ is None else environ
    if env.get(override_env, "").strip() == override_value:
        return True
    if match == "contains":
        return marker in database_name
    if match == "endswith":
        return database_name.endswith(marker)
    raise ValueError(f"unknown database name match mode {match!r}")


def ensure_destructive_database_name(
    database_name: str,
    *,
    override_env: str,
    marker: str = DEFAULT_TEST_DATABASE_MARKER,
    match: DatabaseNameMatch = "contains",
    override_value: str = "1",
    environ: Mapping[str, str] | None = None,
    error_context: str = "the test suite truncates every table",
) -> None:
    """Raise :class:`DestructiveDatabaseError` for a non-disposable database."""
    if destructive_database_allowed(
        database_name,
        override_env=override_env,
        marker=marker,
        match=match,
        override_value=override_value,
        environ=environ,
    ):
        return
    requirement = f"contains {marker!r}" if match == "contains" else f"ends with {marker!r}"
    raise DestructiveDatabaseError(
        f"Refusing destructive test fixtures against database {database_name!r}: "
        f"{error_context}. Use a database whose name {requirement} "
        f"(for example {database_name or 'app'}_test), or set "
        f"{override_env}={override_value} to acknowledge that the database "
        "will be destroyed."
    )


def ensure_destructive_database_url(
    url: str,
    *,
    override_env: str,
    marker: str = DEFAULT_TEST_DATABASE_MARKER,
    match: DatabaseNameMatch = "contains",
    override_value: str = "1",
    environ: Mapping[str, str] | None = None,
    label: str = "test database URL",
    error_context: str = "the test suite truncates every table",
) -> str:
    """Validate and return *url* after applying the destructive-database guard."""
    normalized = normalize_postgres_url(url, label=label)
    database_name = database_name_from_url(normalized)
    ensure_destructive_database_name(
        database_name,
        override_env=override_env,
        marker=marker,
        match=match,
        override_value=override_value,
        environ=environ,
        error_context=error_context,
    )
    return url.strip()


def quote_identifier(name: str) -> str:
    """Quote a PostgreSQL identifier safely (double quotes doubled)."""
    if not isinstance(name, str) or not name:
        raise ValueError("SQL identifier must be a non-empty string")
    return '"' + name.replace('"', '""') + '"'


def _table_name(table: str | object) -> tuple[str, str | None]:
    if isinstance(table, str):
        return table, None
    name = getattr(table, "name", None)
    if not isinstance(name, str):
        raise TypeError(f"table must be a string or have a string .name, got {table!r}")
    schema = getattr(table, "schema", None)
    return name, schema if isinstance(schema, str) else None


def truncate_sql(
    tables: Iterable[str | object],
    *,
    schema: str | None = None,
    restart_identity: bool = True,
    cascade: bool = True,
) -> str:
    """Build a ``TRUNCATE ... [RESTART IDENTITY] [CASCADE]`` statement.

    Table arguments may be plain names or SQLAlchemy-style objects exposing
    ``.name`` (and optionally ``.schema``); identifiers are always quoted.
    """
    rendered: list[str] = []
    for table in tables:
        name, table_schema = _table_name(table)
        effective_schema = schema if schema is not None else table_schema
        qualified = quote_identifier(name)
        if effective_schema:
            qualified = f"{quote_identifier(effective_schema)}.{qualified}"
        rendered.append(qualified)
    if not rendered:
        raise ValueError("truncate_sql requires at least one table")
    clause = "TRUNCATE " + ", ".join(rendered)
    if restart_identity:
        clause += " RESTART IDENTITY"
    if cascade:
        clause += " CASCADE"
    return clause
