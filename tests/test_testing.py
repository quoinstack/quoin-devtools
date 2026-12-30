"""Pytest-free database guards/URL/SQL helpers and optional pytest wrappers."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from quoin_devtools.pytest_helpers import (
    database_name,
    destructive_database_guard,
    require_destructive_database_url,
    require_test_database_url,
)
from quoin_devtools.testing import (
    DestructiveDatabaseError,
    database_name_from_url,
    destructive_database_allowed,
    ensure_destructive_database_name,
    ensure_destructive_database_url,
    normalize_postgres_url,
    quote_identifier,
    truncate_sql,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("postgres://u:p@h:5432/db", "postgresql://u:p@h:5432/db"),
        ("postgresql://u:p@h/db", "postgresql://u:p@h/db"),
        (
            "POSTGRES://u:p@h/db",
            "postgresql://u:p@h/db",
        ),
        (
            "postgresql+psycopg://u:p@h/db",
            "postgresql+psycopg://u:p@h/db",
        ),
        ("  postgresql://u:p@h/db?sslmode=disable  ", "postgresql://u:p@h/db?sslmode=disable"),
    ],
)
def test_normalize_postgres_url_keeps_schemes(raw: str, expected: str) -> None:
    assert normalize_postgres_url(raw) == expected


def test_normalize_postgres_url_driver_options() -> None:
    assert (
        normalize_postgres_url("postgres://u@h/db", driver="asyncpg")
        == "postgresql+asyncpg://u@h/db"
    )
    assert (
        normalize_postgres_url("postgresql://u@h/db", driver="postgresql+asyncpg")
        == "postgresql+asyncpg://u@h/db"
    )
    assert (
        normalize_postgres_url("postgresql+psycopg://u@h/db", driver="asyncpg")
        == "postgresql+psycopg://u@h/db"
    )
    assert (
        normalize_postgres_url("postgresql+psycopg://u@h/db", driver="asyncpg", replace_driver=True)
        == "postgresql+asyncpg://u@h/db"
    )


def test_normalize_postgres_url_errors() -> None:
    for bad in ("", "   "):
        with pytest.raises(ValueError, match="is empty"):
            normalize_postgres_url(bad)
    with pytest.raises(ValueError, match="is not a PostgreSQL URL"):
        normalize_postgres_url("postgresql:/missing")
    for bad in ("mysql://u@h/db", "sqlite:///x", "postgres://"):
        if bad == "postgres://":
            assert normalize_postgres_url(bad) == "postgresql://"
            continue
        with pytest.raises(ValueError, match="must be a PostgreSQL URL"):
            normalize_postgres_url(bad, label="APP_URL")
    for scheme in ("postgresfoo", "postgresql+", "postgresql+bad/scheme"):
        with pytest.raises(ValueError, match="must be a PostgreSQL URL"):
            normalize_postgres_url(f"{scheme}://user:supersecret@host/db")
        with pytest.raises(ValueError, match="must be a PostgreSQL URL") as exc:
            normalize_postgres_url(f"{scheme}://user:supersecret@host/db")
        assert "supersecret" not in str(exc.value)
    with pytest.raises(ValueError, match="must be a PostgreSQL URL") as exc:
        normalize_postgres_url("user:supersecret@postgresql://host/db")
    assert "supersecret" not in str(exc.value)
    with pytest.raises(ValueError, match="is not a PostgreSQL URL") as exc:
        normalize_postgres_url("supersecret-without-scheme")
    assert "supersecret" not in str(exc.value)
    with pytest.raises(ValueError, match="driver must not be empty"):
        normalize_postgres_url("postgresql://u@h/db", driver="  ")
    for bad_driver in ("bad/scheme", "postgresql+bad/scheme", "+asyncpg", "async pg"):
        with pytest.raises(ValueError, match="driver must be a valid postgresql\\+<driver>"):
            normalize_postgres_url("postgresql://u@h/db", driver=bad_driver)
    with pytest.raises(ValueError, match="is not a PostgreSQL URL"):
        normalize_postgres_url("postgresql://u@h/db"[:10])


def test_database_name_and_guard_policy() -> None:
    assert database_name_from_url("postgresql://u@h:5432/app_test?x=1") == "app_test"
    assert database_name_from_url("postgresql://u@h/%74est") == "test"
    assert database_name_from_url("postgresql://u@h/") == ""

    assert destructive_database_allowed("dispatch_test", override_env="ALLOW", environ={})
    assert not destructive_database_allowed("dispatch", override_env="ALLOW", environ={})
    assert destructive_database_allowed("dispatch", override_env="ALLOW", environ={"ALLOW": "1"})
    assert destructive_database_allowed(
        "dispatch", override_env="ALLOW", match="endswith", marker="patch", environ={}
    )
    assert not destructive_database_allowed(
        "dispatch", override_env="ALLOW", match="endswith", marker="_test", environ={}
    )
    with pytest.raises(ValueError, match="marker must not be empty"):
        destructive_database_allowed("x", override_env="ALLOW", marker="", environ={})
    with pytest.raises(ValueError, match="unknown database name match"):
        destructive_database_allowed(
            "x",
            override_env="ALLOW",
            match="startswith",
            environ={},  # type: ignore[arg-type]
        )


def test_ensure_destructive_name_and_url() -> None:
    ensure_destructive_database_name("app_test", override_env="ALLOW", environ={})
    with pytest.raises(DestructiveDatabaseError, match="contains '_test'") as exc:
        ensure_destructive_database_name("app", override_env="ALLOW", environ={})
    assert "Refusing destructive test fixtures against database 'app'" in str(exc.value)
    assert "ALLOW=1" in str(exc.value)
    with pytest.raises(DestructiveDatabaseError, match="ends with '_test'"):
        ensure_destructive_database_name(
            "test_app",
            override_env="ALLOW",
            match="endswith",
            environ={},
        )
    ensure_destructive_database_name("app", override_env="ALLOW", environ={"ALLOW": "1"})

    url = "postgres://u:p@h:5432/app_test"
    assert ensure_destructive_database_url(url, override_env="ALLOW", environ={}) == url
    with pytest.raises(DestructiveDatabaseError, match="database 'app'"):
        ensure_destructive_database_url("postgresql://u:p@h/app", override_env="ALLOW", environ={})
    with pytest.raises(ValueError, match="must be a PostgreSQL URL"):
        ensure_destructive_database_url("mysql://u@h/db", override_env="ALLOW", environ={})
    assert (
        ensure_destructive_database_url(
            url,
            override_env="ALLOW",
            environ={},
            error_context="migrations drop the schema",
        )
        == url
    )


def test_quote_identifier_and_truncate_sql() -> None:
    assert quote_identifier("table") == '"table"'
    assert quote_identifier('we"ird') == '"we""ird"'
    with pytest.raises(ValueError, match="non-empty"):
        quote_identifier("")
    with pytest.raises(ValueError, match="non-empty"):
        quote_identifier(1)  # type: ignore[arg-type]

    assert truncate_sql(["agents", "runs"]) == 'TRUNCATE "agents", "runs" RESTART IDENTITY CASCADE'
    assert (
        truncate_sql(
            [SimpleNamespace(name="t1", schema="public"), SimpleNamespace(name="t2")],
            restart_identity=False,
        )
        == 'TRUNCATE "public"."t1", "t2" CASCADE'
    )
    assert (
        truncate_sql(
            ["t1"],
            schema="custom",
            restart_identity=False,
            cascade=False,
        )
        == 'TRUNCATE "custom"."t1"'
    )
    with pytest.raises(ValueError, match="at least one table"):
        truncate_sql([])
    with pytest.raises(TypeError, match="table must be a string"):
        truncate_sql([object()])
    with pytest.raises(ValueError, match="non-empty"):
        truncate_sql([""])


def test_pytest_helpers() -> None:
    assert (
        require_test_database_url(
            "APP_DB", driver="asyncpg", environ={"APP_DB": "postgres://u@h/db"}
        )
        == "postgresql+asyncpg://u@h/db"
    )
    with pytest.raises(pytest.UsageError, match="APP_DB is not set"):
        require_test_database_url("APP_DB", environ={})
    with pytest.raises(pytest.UsageError, match="custom missing"):
        require_test_database_url("APP_DB", environ={}, missing_message="custom missing")
    with pytest.raises(pytest.UsageError, match="must be a PostgreSQL URL"):
        require_test_database_url("APP_DB", environ={"APP_DB": "mysql://u@h/db"})

    assert (
        require_destructive_database_url(
            "APP_DB",
            override_env="ALLOW",
            driver="asyncpg",
            environ={"APP_DB": "postgres://u@h/app_test"},
        )
        == "postgresql+asyncpg://u@h/app_test"
    )
    with pytest.raises(pytest.UsageError, match="Refusing destructive"):
        require_destructive_database_url(
            "APP_DB",
            override_env="ALLOW",
            match="endswith",
            environ={"APP_DB": "postgresql://u@h/app_test_extra"},
        )
    assert (
        require_destructive_database_url(
            "APP_DB",
            override_env="ALLOW",
            environ={"APP_DB": "postgresql://u@h/app", "ALLOW": "1"},
        )
        == "postgresql://u@h/app"
    )
    assert (
        destructive_database_guard(
            "postgresql://u@h/app_test",
            override_env="ALLOW",
            environ={},
        )
        == "postgresql://u@h/app_test"
    )
    with pytest.raises(pytest.UsageError, match="Refusing destructive"):
        destructive_database_guard("postgresql://u@h/app", override_env="ALLOW", environ={})
    with pytest.raises(pytest.UsageError, match="not a PostgreSQL URL"):
        destructive_database_guard("not-a-url", override_env="ALLOW", environ={})
    assert database_name("postgresql://u@h/app") == "app"


def test_url_errors_omit_credentials_and_reject_postgres_prefix_schemes() -> None:
    for bad_url in (
        "mysql://user:supersecret@host/db",
        "postgresfoo://user:supersecret@host/db",
        "supersecret-no-scheme",
    ):
        with pytest.raises(ValueError) as exc:
            ensure_destructive_database_url(bad_url, override_env="ALLOW", environ={})
        text = str(exc.value)
        assert "supersecret" not in text
        assert "user@" not in text

    with pytest.raises(pytest.UsageError) as exc:
        require_test_database_url("APP_DB", environ={"APP_DB": "postgresfoo://u:supersecret@h/db"})
    assert "supersecret" not in str(exc.value)
    with pytest.raises(pytest.UsageError) as exc:
        destructive_database_guard(
            "postgresfoo://u:supersecret@h/db", override_env="ALLOW", environ={}
        )
    assert "supersecret" not in str(exc.value)
    assert (
        require_test_database_url("APP_DB", environ={"APP_DB": "postgresql+psycopg://u:p@h/db"})
        == "postgresql+psycopg://u:p@h/db"
    )
