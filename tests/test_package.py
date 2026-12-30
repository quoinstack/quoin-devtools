"""Public package surface, optional-dependency isolation and CLI smoke tests."""

from __future__ import annotations

import importlib
import subprocess
import sys
import tomllib
from pathlib import Path

import quoin_devtools

SUBMODULES = (
    "migration_lint",
    "ci_parity",
    "verify",
    "openapi",
    "versioning",
    "client",
    "testing",
)
CLI_MODULES = ("migration_lint", "ci_parity", "versioning", "client")


def test_version_matches_pyproject() -> None:
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    assert quoin_devtools.__version__ == data["project"]["version"]
    assert data["project"]["name"] == "quoin-devtools"
    assert data["project"]["requires-python"] == ">=3.14"
    assert data["project"]["dependencies"] == []


def test_all_declared_names_resolve() -> None:
    for name in quoin_devtools.__all__:
        assert hasattr(quoin_devtools, name), name


def test_submodules_import() -> None:
    for name in SUBMODULES:
        assert importlib.import_module(f"quoin_devtools.{name}") is not None


def test_core_imports_do_not_load_pytest_or_web_frameworks() -> None:
    names = ["quoin_devtools", *(f"quoin_devtools.{name}" for name in SUBMODULES)]
    code = (
        "import sys\n"
        f"for name in {names!r}:\n"
        "    __import__(name)\n"
        "banned = {'pytest', 'fastapi', 'starlette', 'sqlalchemy', 'pydantic'}\n"
        "loaded = banned & set(sys.modules)\n"
        "assert not loaded, loaded\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_pytest_helpers_is_optional_and_imports_when_requested() -> None:
    code = "import sys\nimport quoin_devtools.pytest_helpers\nassert 'pytest' in sys.modules\n"
    subprocess.run([sys.executable, "-c", code], check=True)


def test_module_cli_help_smoke() -> None:
    for module in CLI_MODULES:
        result = subprocess.run(
            [sys.executable, "-m", f"quoin_devtools.{module}", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, (module, result.stderr)
        assert "usage:" in result.stdout.lower()


def test_verify_module_main_reports_helper_only() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "quoin_devtools.verify"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "helper module" in result.stderr
