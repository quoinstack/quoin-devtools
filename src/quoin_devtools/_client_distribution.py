"""Wheel/sdist shape and metadata checks.

This module is internal to :mod:`quoin_devtools.client`; the public names are
re-exported from that facade for stable imports.
"""

from __future__ import annotations

import argparse
import gzip
import re
import sys
import tarfile
import tomllib
import zipfile
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from email import message_from_string
from pathlib import Path
from typing import Any

DEFAULT_FORBIDDEN_WHEEL = re.compile(
    r"(^|/)(tests?|scripts|__pycache__|[.]pytest_cache|[.]mypy_cache|[.]ruff_cache"
    r"|[.]venv)(/|$)"
    r"|(^|/)[.]env([.]|$)"
    r"|(^|/)(uv[.]lock|pyproject[.]toml|[.]coverage)([^/]*)?$"
)
DEFAULT_FORBIDDEN_SDIST = re.compile(
    r"(^|/)([.]import_linter_cache|[.]mypy_cache|[.]pytest_cache|[.]ruff_cache"
    r"|[.]venv|__pycache__|dist|build)(/|$)"
    r"|(^|/)[.]env([.]|$)"
    r"|(^|/)[.]coverage"
)
_GNU_TAR_MAGIC = b"ustar  \x00"
_POSIX_TAR_MAGIC = b"ustar\x0000"
_PAX_TYPEFLAGS = (b"x", b"g")


def normalize_distribution_name(name: str) -> str:
    """PEP 503-style wheel/sdist filename normalization."""
    return re.sub(r"[-_.]+", "_", name).lower()


@dataclass(frozen=True)
class DistributionSpec:
    """Expected publishable distributions and their allowed shape."""

    distribution: str
    version: str
    package: str | None = None
    required_wheel_entries: tuple[str, ...] = ()
    required_sdist_entries: tuple[str, ...] = ("PKG-INFO", "pyproject.toml")
    forbidden_wheel: re.Pattern[str] = DEFAULT_FORBIDDEN_WHEEL
    forbidden_sdist: re.Pattern[str] = DEFAULT_FORBIDDEN_SDIST
    expected_python: str | None = None
    required_dependencies: tuple[str, ...] = ()
    require_py_typed: bool = True
    check_sdist: bool = True
    require_sdist_single_root: bool = True
    require_sdist_pax_headers: bool = False

    def wheel_entries(self) -> tuple[str, ...]:
        entries = list(self.required_wheel_entries)
        if self.package:
            init = f"{self.package}/__init__.py"
            if init not in entries:
                entries.append(init)
            if self.require_py_typed:
                typed = f"{self.package}/py.typed"
                if typed not in entries:
                    entries.append(typed)
        return tuple(entries)


def _wheel_metadata(archive: zipfile.ZipFile) -> dict[str, Any] | None:
    metadata_name = next(
        (name for name in archive.namelist() if name.endswith(".dist-info/METADATA")),
        None,
    )
    if metadata_name is None:
        return None
    parsed = message_from_string(archive.read(metadata_name).decode("utf-8", errors="replace"))
    return {
        "name": parsed.get("Name"),
        "version": parsed.get("Version"),
        "requires_python": parsed.get("Requires-Python"),
        "requires_dist": parsed.get_all("Requires-Dist") or [],
    }


def check_wheel(wheel: Path, spec: DistributionSpec) -> list[str]:
    """Every problem with *wheel*; empty means it is publishable."""
    wheel = Path(wheel)
    problems: list[str] = []
    normalized = normalize_distribution_name(spec.distribution)
    expected_prefix = f"{normalized}-{spec.version}-"
    if wheel.suffix != ".whl":
        problems.append(f"not a wheel: {wheel.name}")
    if not wheel.name.startswith(expected_prefix):
        problems.append(f"unexpected wheel name {wheel.name!r} (want {expected_prefix}*.whl)")
    try:
        with zipfile.ZipFile(wheel) as archive:
            names = archive.namelist()
            metadata = _wheel_metadata(archive)
    except (OSError, zipfile.BadZipFile) as error:
        problems.append(f"cannot read wheel {wheel.name}: {error}")
        return problems
    bad = sorted(name for name in names if spec.forbidden_wheel.search(name))
    if bad:
        problems.append(f"forbidden wheel entries: {bad}")
    missing = [entry for entry in spec.wheel_entries() if entry not in names]
    if missing:
        problems.append(f"missing wheel entries: {missing}")
    if metadata is None:
        problems.append("wheel has no .dist-info/METADATA")
        return problems
    if metadata["name"] != spec.distribution:
        problems.append(f"METADATA Name is {metadata['name']!r}, expected {spec.distribution!r}")
    if metadata["version"] != spec.version:
        problems.append(f"METADATA Version is {metadata['version']!r}, expected {spec.version!r}")
    if (
        spec.expected_python is not None
        and str(metadata["requires_python"] or "").strip() != spec.expected_python
    ):
        problems.append(
            f"METADATA Requires-Python is {metadata['requires_python']!r}, "
            f"expected {spec.expected_python!r}"
        )
    for dependency in spec.required_dependencies:
        pattern = re.compile(rf"^{re.escape(dependency)}(?![A-Za-z0-9_.-])", re.IGNORECASE)
        if not any(pattern.match(item) for item in metadata["requires_dist"]):
            problems.append(f"METADATA does not require {dependency}")
    return problems


def _check_sdist_headers(sdist: Path) -> list[str]:
    problems: list[str] = []
    try:
        with gzip.open(sdist, "rb") as archive:
            header = archive.read(512)
    except (OSError, EOFError, zlib.error) as error:
        return [f"sdist {sdist.name} is not a readable gzip archive: {error}"]
    if len(header) < 512:
        problems.append(f"sdist {sdist.name} has a truncated tar header")
        return problems
    typeflag = header[156:157]
    magic = header[257:265]
    if magic == _GNU_TAR_MAGIC:
        problems.append(f"sdist {sdist.name} uses GNU tar headers; POSIX/pax headers are required")
    elif magic != _POSIX_TAR_MAGIC and typeflag not in _PAX_TYPEFLAGS:
        problems.append(
            f"sdist {sdist.name} does not use POSIX/pax tar headers "
            f"(magic {magic!r}, typeflag {typeflag!r})"
        )
    return problems


def check_sdist(sdist: Path, spec: DistributionSpec) -> list[str]:
    """Every problem with *sdist*; empty means it is publishable."""
    sdist = Path(sdist)
    problems: list[str] = []
    normalized = normalize_distribution_name(spec.distribution)
    expected_name = f"{normalized}-{spec.version}.tar.gz"
    if sdist.name != expected_name:
        problems.append(f"unexpected sdist name {sdist.name!r} (want {expected_name!r})")
    if spec.require_sdist_pax_headers:
        from quoin_devtools import client as _client

        problems.extend(_client._check_sdist_headers(sdist))
    try:
        with tarfile.open(sdist, "r:gz") as archive:
            names = archive.getnames()
    except (OSError, EOFError, tarfile.TarError) as error:
        problems.append(f"cannot read sdist {sdist.name}: {error}")
        return problems
    if not names:
        problems.append("sdist is empty")
        return problems
    root = names[0].split("/", 1)[0]
    prefix = root + "/"
    relative = [name[len(prefix) :] for name in names if name.startswith(prefix)]
    if spec.require_sdist_single_root and any(
        name != root and not name.startswith(prefix) for name in names
    ):
        problems.append("sdist has entries outside its top-level directory")
    bad = sorted(name for name in relative if spec.forbidden_sdist.search(name))
    if bad:
        problems.append(f"forbidden sdist entries: {bad}")
    missing = [entry for entry in spec.required_sdist_entries if entry not in relative]
    if missing:
        problems.append(f"missing sdist entries: {missing}")
    return problems


def check_distributions(dist_dir: Path, spec: DistributionSpec) -> list[str]:
    """Check exactly one expected wheel (and sdist when configured) in *dist_dir*."""
    from quoin_devtools import client as _client

    dist = Path(dist_dir)
    problems: list[str] = []
    wheels = sorted(dist.glob("*.whl"))
    if len(wheels) != 1:
        problems.append(f"expected exactly one wheel in {dist}, found {len(wheels)}")
    else:
        problems.extend(_client.check_wheel(wheels[0], spec))
    if spec.check_sdist:
        sdists = sorted(dist.glob("*.tar.gz"))
        if len(sdists) != 1:
            problems.append(f"expected exactly one sdist in {dist}, found {len(sdists)}")
        else:
            problems.extend(_client.check_sdist(sdists[0], spec))
    return problems


def spec_from_pyproject(
    project_dir: Path,
    *,
    package: str | None = None,
    required_wheel_entries: tuple[str, ...] = (),
    required_sdist_entries: tuple[str, ...] = ("PKG-INFO", "pyproject.toml"),
    expected_python: str | None = None,
    required_dependencies: tuple[str, ...] = (),
    require_py_typed: bool = True,
    check_sdist: bool = True,
    require_sdist_single_root: bool = True,
    require_sdist_pax_headers: bool = False,
) -> DistributionSpec:
    """Build a :class:`DistributionSpec` from a repository's pyproject.toml."""
    project_path = Path(project_dir) / "pyproject.toml"
    data = tomllib.loads(project_path.read_text(encoding="utf-8"))
    project = data.get("project")
    if not isinstance(project, Mapping):
        raise ValueError(f"{project_path} has no [project] table")
    name = project.get("name")
    version = project.get("version")
    if not isinstance(name, str) or not isinstance(version, str):
        raise ValueError(f"{project_path} needs [project] name and version")
    if expected_python is None:
        raw_python = project.get("requires-python")
        expected_python = raw_python if isinstance(raw_python, str) else None
    resolved_package = package if package is not None else normalize_distribution_name(name)
    return DistributionSpec(
        distribution=name,
        version=version,
        package=resolved_package,
        required_wheel_entries=required_wheel_entries,
        required_sdist_entries=required_sdist_entries,
        expected_python=expected_python,
        required_dependencies=required_dependencies,
        require_py_typed=require_py_typed,
        check_sdist=check_sdist,
        require_sdist_single_root=require_sdist_single_root,
        require_sdist_pax_headers=require_sdist_pax_headers,
    )


def check_wheel_main(argv: Sequence[str] | None = None) -> int:
    """CLI: inspect built distributions from a project's pyproject.toml spec."""
    parser = argparse.ArgumentParser(
        description="Inspect built wheels/sdists against pyproject.toml metadata."
    )
    parser.add_argument("--dist", type=Path, default=Path("dist"))
    parser.add_argument("--project-dir", type=Path, default=Path("."))
    parser.add_argument("--package", default=None, help="import package name")
    parser.add_argument(
        "--require-entry",
        action="append",
        default=[],
        help="required wheel entry (repeatable)",
    )
    parser.add_argument(
        "--require-sdist-entry",
        action="append",
        default=[],
        help="additional required sdist entry (repeatable)",
    )
    parser.add_argument("--no-sdist", action="store_true", help="skip sdist checks")
    parser.add_argument(
        "--allow-missing-py-typed",
        action="store_true",
        help="do not require <package>/py.typed",
    )
    parser.add_argument(
        "--require-pax-headers",
        action="store_true",
        help="require POSIX/pax tar headers in the sdist",
    )
    args = parser.parse_args(argv)
    try:
        spec = spec_from_pyproject(
            args.project_dir,
            package=args.package,
            required_wheel_entries=tuple(args.require_entry),
            required_sdist_entries=(
                "PKG-INFO",
                "pyproject.toml",
                *args.require_sdist_entry,
            ),
            require_py_typed=not args.allow_missing_py_typed,
            check_sdist=not args.no_sdist,
            require_sdist_pax_headers=args.require_pax_headers,
        )
    except (OSError, ValueError, tomllib.TOMLDecodeError) as error:
        print(f"distribution check error: {error}", file=sys.stderr)
        return 2
    problems = check_distributions(args.dist, spec)
    if problems:
        for problem in problems:
            print(f"failure: {problem}", file=sys.stderr)
        return 1
    wheel = next(Path(args.dist).glob("*.whl"))
    if spec.check_sdist:
        sdist = next(Path(args.dist).glob("*.tar.gz"))
        print(f"{wheel.name} and {sdist.name} OK")
    else:
        print(f"{wheel.name} OK")
    return 0
