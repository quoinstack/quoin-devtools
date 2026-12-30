"""Version parity, bump and rollback helpers with repo-owned target maps.

Repositories define their version sources (pyproject, ``__version__``,
``package.json``, ``uv.lock`` root entry, exact dependency pins or arbitrary
named-group regexes) as :class:`VersionTarget` values or in a small TOML config.
Canonical versions are PEP 440; mirror formats are ``pep440``, ``semver`` (the
roadmap spelling ``X.Y.Z-alpha.N``) or ``literal`` (the canonical spelling as
written). Writes are atomic per file, all targets are rendered and validated
before anything is written, and a failure rolls back already-written files.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

VersionFormat = Literal["pep440", "semver", "literal"]
VersionPart = Literal["major", "minor", "patch"]

_SEMVER = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<label>alpha|beta|rc)\.(?P<number>0|[1-9]\d*))?$"
)
_PEP440 = re.compile(
    r"^v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)"
    r"(?:[-_.]?(?P<label>alpha|beta|preview|pre|rc|a|b|c)[-_.]?(?P<number>\d+)?)?$",
    re.IGNORECASE,
)
_PEP440_LABELS = {
    "a": "alpha",
    "alpha": "alpha",
    "b": "beta",
    "beta": "beta",
    "c": "rc",
    "pre": "rc",
    "preview": "rc",
    "rc": "rc",
}
_TO_PEP440 = {"alpha": "a", "beta": "b", "rc": "rc"}

PYPROJECT_PATTERN = r'^version\s*=\s*"(?P<version>[^"]+)"'
INIT_PATTERN = r'^__version__\s*=\s*"(?P<version>[^"]+)"'
_VALID_FORMATS = frozenset({"pep440", "semver", "literal"})


def _pep440_parts(version: str) -> tuple[str, str | None, int]:
    match = _PEP440.match(version.strip())
    if match is None:
        raise ValueError(
            f"{version!r} is not a supported PEP 440 version (X.Y.Z[-alpha.N|-beta.N|-rc.N])"
        )
    base = f"{int(match['major'])}.{int(match['minor'])}.{int(match['patch'])}"
    label = match["label"]
    if label is None:
        return base, None, 0
    return base, _PEP440_LABELS[label.lower()], int(match["number"] or 0)


def canonical_pep440(version: str) -> str:
    """Normalize any supported PEP 440 spelling to ``X.Y.Z[aN|bN|rcN]``."""
    base, label, number = _pep440_parts(version)
    return base if label is None else f"{base}{_TO_PEP440[label]}{number}"


def normalize_semver(version: str) -> str:
    """Validate a mirror's SemVer label and return it unchanged."""
    if _SEMVER.match(version) is None:
        raise ValueError(f"{version!r} is not MAJOR.MINOR.PATCH[-alpha.N|-beta.N|-rc.N]")
    return version


def semver_to_pep440(version: str) -> str:
    """Map the roadmap SemVer label to its canonical PEP 440 spelling."""
    match = _SEMVER.match(version)
    if match is None:
        raise ValueError(f"{version!r} is not MAJOR.MINOR.PATCH[-alpha.N|-beta.N|-rc.N]")
    base = f"{match['major']}.{match['minor']}.{match['patch']}"
    label = match["label"]
    return base if label is None else f"{base}{_TO_PEP440[label]}{match['number']}"


def pep440_to_semver(version: str) -> str:
    """Map any supported PEP 440 spelling to the canonical SemVer label."""
    base, label, number = _pep440_parts(version)
    return base if label is None else f"{base}-{label}.{number}"


def increment_version(current: str, part: str) -> str:
    """Increment ``major``/``minor``/``patch`` on a plain ``X.Y.Z`` base."""
    if part not in {"major", "minor", "patch"}:
        raise ValueError(f"unknown version part {part!r}; expected major, minor or patch")
    base, _, _ = _pep440_parts(current)
    major, minor, patch = (int(piece) for piece in base.split("."))
    if part == "major":
        major, minor, patch = major + 1, 0, 0
    elif part == "minor":
        minor, patch = minor + 1, 0
    else:
        patch += 1
    return f"{major}.{minor}.{patch}"


def resolve_bump_spec(current: str, raw: str) -> str:
    """Resolve ``major|minor|patch`` or an explicit supported version spec."""
    candidate = raw.strip()
    if candidate in {"major", "minor", "patch"}:
        return increment_version(current, candidate)
    canonical_pep440(candidate)
    return candidate


@dataclass(frozen=True)
class VersionTarget:
    """One place a version is stored, located by a regex or root JSON property."""

    name: str
    path: str
    pattern: str
    format: VersionFormat = "pep440"
    section: str | None = None
    root_json_key: str | None = None

    def __post_init__(self) -> None:
        if self.format not in _VALID_FORMATS:
            raise ValueError(f"unknown version format {self.format!r}")


@dataclass(frozen=True)
class VersionChange:
    """One target value changed by a bump or rollback."""

    target: str
    path: str
    old: str
    new: str


def pyproject_target(
    path: str = "pyproject.toml",
    *,
    name: str | None = None,
    format: VersionFormat = "pep440",
) -> VersionTarget:
    """Target the ``[project] version`` field of a pyproject file."""
    return VersionTarget(
        name=name or path,
        path=path,
        pattern=PYPROJECT_PATTERN,
        format=format,
        section="project",
    )


def init_version_target(
    path: str = "__init__.py",
    *,
    name: str | None = None,
    format: VersionFormat = "semver",
) -> VersionTarget:
    """Target an ``__version__ = "..."`` literal."""
    return VersionTarget(name=name or path, path=path, pattern=INIT_PATTERN, format=format)


def package_json_target(
    path: str = "web/package.json",
    *,
    name: str | None = None,
    format: VersionFormat = "semver",
) -> VersionTarget:
    """Target the root ``"version": "..."`` property of a package.json file.

    The location is structural JSON scanning, so nested dependency objects
    containing their own ``version`` properties never match.
    """
    return VersionTarget(
        name=name or path,
        path=path,
        pattern="",
        format=format,
        root_json_key="version",
    )


def uv_lock_target(
    package: str,
    path: str = "uv.lock",
    *,
    name: str | None = None,
    format: VersionFormat = "pep440",
) -> VersionTarget:
    """Target the version recorded for *package* in a uv.lock file."""
    pattern = (
        r'(?ms)^\[\[package\]\]\r?\nname = "'
        + re.escape(package)
        + r'"\r?\nversion = "(?P<version>[^"]+)"'
    )
    return VersionTarget(name=name or path, path=path, pattern=pattern, format=format)


def pin_target(
    path: str,
    package: str,
    *,
    name: str | None = None,
    format: VersionFormat = "literal",
) -> VersionTarget:
    """Target an exact ``"package==<version>"`` dependency pin.

    Token boundaries prevent ``foo`` from matching ``quoin-foo==...`` and
    quotes are optional so both quoted dependency arrays and plain files work.
    """
    pattern = (
        r"(?i)(?<![A-Za-z0-9._-])"
        r'["\']?' + re.escape(package) + r'==(?P<version>[^"\'\s,;)]+)'
        r'["\']?'
        r"(?![A-Za-z0-9._-])"
    )
    return VersionTarget(
        name=name or f"{path} ({package} pin)",
        path=path,
        pattern=pattern,
        format=format,
    )


def regex_target(
    name: str,
    path: str,
    pattern: str,
    *,
    format: VersionFormat = "pep440",
    section: str | None = None,
) -> VersionTarget:
    """Target an arbitrary regex with one ``(?P<version>...)`` named group."""
    return VersionTarget(name=name, path=path, pattern=pattern, format=format, section=section)


def _compiled(target: VersionTarget) -> re.Pattern[str]:
    try:
        compiled = re.compile(target.pattern, re.MULTILINE)
    except re.error as error:
        raise ValueError(f"{target.name}: invalid version pattern: {error}") from error
    if "version" not in compiled.groupindex:
        raise ValueError(f"{target.name}: version pattern must contain a (?P<version>...) group")
    return compiled


def _section_bounds(text: str, section: str) -> tuple[int, int]:
    header = re.compile(rf"^\[{re.escape(section)}\][ \t]*(?:#.*)?(?:\r?\n|$)")
    next_header = re.compile(r"^\[")
    start: int | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        if start is None:
            if header.match(line):
                start = offset + len(line)
        elif next_header.match(line):
            return start, offset
        offset += len(line)
    if start is None:
        raise ValueError(f"section [{section}] not found")
    return start, len(text)


def _json_root_property_span(
    text: str, key: str, target_name: str, path: str
) -> tuple[str, int, int]:
    """Locate a root-object string property in JSON, preserving formatting."""
    decoder = json.JSONDecoder()
    length = len(text)
    index = 0
    while index < length and text[index] in " \t\r\n":
        index += 1
    if index >= length or text[index] != "{":
        raise ValueError(f"{target_name}: root of {path} is not a JSON object")
    index += 1
    matches: list[tuple[str, int, int]] = []
    while True:
        while index < length and text[index] in " \t\r\n":
            index += 1
        if index < length and text[index] == "}":
            index += 1
            break
        try:
            property_name, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError as error:
            raise ValueError(f"{target_name}: invalid JSON in {path}: {error.msg}") from error
        if not isinstance(property_name, str) or end > length:
            raise ValueError(f"{target_name}: invalid JSON object key in {path}")
        index = end
        while index < length and text[index] in " \t\r\n":
            index += 1
        if index >= length or text[index] != ":":
            raise ValueError(f"{target_name}: expected ':' after property in {path}")
        index += 1
        while index < length and text[index] in " \t\r\n":
            index += 1
        value_start = index
        try:
            value, value_end = decoder.raw_decode(text, index)
        except json.JSONDecodeError as error:
            raise ValueError(f"{target_name}: invalid JSON value in {path}: {error.msg}") from error
        if property_name == key:
            if not isinstance(value, str):
                raise ValueError(
                    f"{target_name}: root JSON property {key!r} in {path} is not a string"
                )
            if (
                value_end - value_start < 2
                or text[value_start] != '"'
                or text[value_end - 1] != '"'
            ):
                raise ValueError(
                    f"{target_name}: could not locate root JSON string {key!r} in {path}"
                )
            matches.append((value, value_start + 1, value_end - 1))
        index = value_end
        while index < length and text[index] in " \t\r\n":
            index += 1
        if index < length and text[index] == ",":
            index += 1
            while index < length and text[index] in " \t\r\n":
                index += 1
            if index < length and text[index] == "}":
                raise ValueError(f"{target_name}: malformed JSON object in {path}")
            continue
        if index < length and text[index] == "}":
            index += 1
            break
        raise ValueError(f"{target_name}: malformed JSON object in {path}")
    if text[index:].strip():
        raise ValueError(f"{target_name}: malformed JSON document in {path}")
    if not matches:
        raise ValueError(f"{target_name}: no root JSON property {key!r} in {path}")
    if len(matches) > 1:
        raise ValueError(
            f"{target_name}: root JSON property {key!r} matched {len(matches)} times in {path}"
        )
    return matches[0]


def _version_span(text: str, target: VersionTarget) -> tuple[str, int, int]:
    if target.root_json_key is not None:
        return _json_root_property_span(text, target.root_json_key, target.name, target.path)
    compiled = _compiled(target)
    region = text
    offset = 0
    if target.section is not None:
        start, end = _section_bounds(text, target.section)
        region = text[start:end]
        offset = start
    matches = list(compiled.finditer(region))
    if not matches:
        where = f"section [{target.section}] of {target.path}" if target.section else target.path
        raise ValueError(f"{target.name}: no version match found in {where}")
    if len(matches) > 1:
        raise ValueError(
            f"{target.name}: version pattern matched {len(matches)} times in {target.path}"
        )
    match = matches[0]
    version = match.group("version")
    if version is None:
        raise ValueError(f"{target.name}: version pattern captured no value")
    start_char, end_char = match.span("version")
    return version, offset + start_char, offset + end_char


def _read_text(path: Path) -> str:
    with path.open(encoding="utf-8", newline="") as handle:
        return handle.read()


def _write_text_atomic(path: Path, text: str) -> None:
    """Write *text* atomically, preserving the file's permission bits."""
    try:
        mode = path.stat().st_mode
    except OSError:
        mode = None
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary_path = Path(temporary)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(temporary_path, mode)
        os.replace(temporary_path, path)
    except BaseException:
        with suppress(OSError):
            temporary_path.unlink(missing_ok=True)
        raise


def read_version(root: Path, target: VersionTarget) -> str:
    """Return the raw version string found for *target* under *root*."""
    text = _read_text(Path(root) / target.path)
    version, _, _ = _version_span(text, target)
    return version


def _canonical_target(targets: Sequence[VersionTarget], canonical: str | None) -> VersionTarget:
    if not targets:
        raise ValueError("at least one version target is required")
    names = [target.name for target in targets]
    if len(set(names)) != len(names):
        raise ValueError("version target names must be unique")
    if canonical is None:
        return targets[0]
    for target in targets:
        if target.name == canonical:
            return target
    raise ValueError(f"canonical target {canonical!r} is not in the target map")


def _expected_for(target: VersionTarget, canonical: str) -> str:
    if target.format == "semver":
        return pep440_to_semver(canonical)
    return canonical


def check_versions(
    root: Path,
    targets: Sequence[VersionTarget],
    *,
    canonical: str | None = None,
) -> list[str]:
    """Every mismatch between the canonical version and the mirror targets."""
    root = Path(root)
    target_list = list(targets)
    canonical_target = _canonical_target(target_list, canonical)
    try:
        raw = read_version(root, canonical_target)
        canonical_version = canonical_pep440(raw)
    except (OSError, ValueError) as error:
        message = str(error)
        if not message.startswith(canonical_target.name):
            message = f"{canonical_target.name}: {message}"
        return [message]
    expected_semver = pep440_to_semver(canonical_version)
    problems: list[str] = []
    for target in target_list:
        if target is canonical_target:
            continue
        try:
            actual = read_version(root, target)
        except (OSError, ValueError) as error:
            message = str(error)
            if not message.startswith(target.name):
                message = f"{target.name}: {message}"
            problems.append(message)
            continue
        if target.format == "semver":
            try:
                normalized = normalize_semver(actual)
            except ValueError as error:
                problems.append(f"{target.name}: {error}")
                continue
            if normalized != expected_semver:
                problems.append(
                    f"{target.name}: {actual} != {expected_semver} "
                    f"(from {canonical_target.name} {raw})"
                )
        elif target.format == "pep440":
            try:
                normalized = canonical_pep440(actual)
            except ValueError as error:
                problems.append(f"{target.name}: {error}")
                continue
            if normalized != canonical_version:
                problems.append(
                    f"{target.name}: {actual} != {canonical_version} "
                    f"(from {canonical_target.name} {raw})"
                )
        else:
            if actual != canonical_version:
                problems.append(
                    f"{target.name}: {actual} != {canonical_version} "
                    f"(from {canonical_target.name} {raw})"
                )
    return problems


def _render_and_write(
    root: Path,
    *,
    targets: Sequence[VersionTarget],
    replacements: Mapping[str, tuple[str, str]],
    dry_run: bool,
) -> list[VersionChange]:
    """Apply per-target ``(expected_current, new)`` replacements atomically."""
    by_path: dict[str, list[VersionTarget]] = {}
    for target in targets:
        if target.name in replacements:
            by_path.setdefault(target.path, []).append(target)
    rendered: dict[Path, str] = {}
    original: dict[Path, str] = {}
    pending: dict[str, VersionChange] = {}
    for relative, path_targets in by_path.items():
        path = Path(root) / relative
        text = _read_text(path)
        original[path] = text
        working = text
        for target in path_targets:
            expected_current, new = replacements[target.name]
            current, start, end = _version_span(working, target)
            if current != expected_current:
                raise ValueError(
                    f"{target.name}: current version {current!r} does not match "
                    f"expected {expected_current!r}"
                )
            pending[target.name] = VersionChange(
                target=target.name,
                path=target.path,
                old=current,
                new=new,
            )
            working = working[:start] + new + working[end:]
        rendered[path] = working
    changes = [pending[target.name] for target in targets if target.name in pending]
    if dry_run:
        return changes
    written: list[Path] = []
    try:
        for path, text in rendered.items():
            if text != original[path]:
                parent = path.parent
                parent.mkdir(parents=True, exist_ok=True)
                _write_text_atomic(path, text)
                written.append(path)
    except BaseException:
        for path in written:
            with suppress(OSError):
                _write_text_atomic(path, original[path])
        raise
    return changes


def bump_version(
    root: Path,
    targets: Sequence[VersionTarget],
    version: str,
    *,
    canonical: str | None = None,
    dry_run: bool = False,
) -> list[VersionChange]:
    """Write one new version to every target, atomically and all-or-nothing."""
    root = Path(root)
    target_list = list(targets)
    _canonical_target(target_list, canonical)
    canonical_version = canonical_pep440(version)
    replacements: dict[str, tuple[str, str]] = {}
    for target in target_list:
        current = read_version(root, target)
        replacements[target.name] = (current, _expected_for(target, canonical_version))
    return _render_and_write(root, targets=target_list, replacements=replacements, dry_run=dry_run)


def rollback_versions(
    root: Path,
    targets: Sequence[VersionTarget],
    changes: Sequence[VersionChange],
    *,
    dry_run: bool = False,
) -> list[VersionChange]:
    """Restore the ``old`` values from *changes* if files still hold the new ones."""
    root = Path(root)
    target_by_name = {target.name: target for target in targets}
    replacements: dict[str, tuple[str, str]] = {}
    for change in changes:
        if change.target not in target_by_name:
            raise ValueError(f"rollback names unknown target {change.target!r}")
        replacements[change.target] = (change.new, change.old)
    return _render_and_write(
        root, targets=list(targets), replacements=replacements, dry_run=dry_run
    )


@dataclass(frozen=True)
class VersioningConfig:
    """Repo-owned root, target map and canonical target name."""

    root: Path
    targets: tuple[VersionTarget, ...]
    canonical: str | None = None


_ALLOWED_CONFIG_KEYS = {"canonical", "targets"}
_ALLOWED_TARGET_KEYS = {
    "name",
    "path",
    "kind",
    "format",
    "pattern",
    "section",
    "package",
}


def _build_config_target(entry: Mapping[str, Any]) -> VersionTarget:
    unknown = sorted(set(entry) - _ALLOWED_TARGET_KEYS)
    if unknown:
        raise ValueError(f"unknown target key(s): {unknown}")
    path = entry.get("path")
    if not isinstance(path, str) or not path:
        raise ValueError("version target needs a non-empty path")
    name = entry.get("name")
    if name is not None and not isinstance(name, str):
        raise ValueError("version target name must be a string")
    kind = entry.get("kind")
    if kind is None:
        kind = "regex" if "pattern" in entry else None
    if not isinstance(kind, str):
        raise ValueError("version target needs kind or pattern")
    raw_format = entry.get("format")
    if raw_format is not None and raw_format not in _VALID_FORMATS:
        raise ValueError(f"unknown version format {raw_format!r}")
    if kind == "pyproject":
        return pyproject_target(
            path,
            name=name,
            format=raw_format if raw_format is not None else "pep440",
        )
    if kind == "init":
        return init_version_target(
            path,
            name=name,
            format=raw_format if raw_format is not None else "semver",
        )
    if kind == "package_json":
        return package_json_target(
            path,
            name=name,
            format=raw_format if raw_format is not None else "semver",
        )
    if kind in {"uv_lock_root", "pin"}:
        package = entry.get("package")
        if not isinstance(package, str) or not package:
            raise ValueError(f"version target kind {kind!r} needs a package name")
        if kind == "uv_lock_root":
            return uv_lock_target(
                package,
                path,
                name=name,
                format=raw_format if raw_format is not None else "pep440",
            )
        return pin_target(
            path,
            package,
            name=name,
            format=raw_format if raw_format is not None else "literal",
        )
    if kind == "regex":
        pattern = entry.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            raise ValueError("version target kind 'regex' needs a pattern")
        section = entry.get("section")
        if section is not None and not isinstance(section, str):
            raise ValueError("version target section must be a string")
        return regex_target(
            name or path,
            path,
            pattern,
            format=raw_format if raw_format is not None else "pep440",
            section=section,
        )
    raise ValueError(f"unknown version target kind {kind!r}")


def load_config(path: Path, *, root: Path | None = None) -> VersioningConfig:
    """Load a TOML/JSON version-target config file.

    Relative target paths resolve against *root*, or the config file's
    directory when *root* is omitted. Each target uses ``kind``
    (``pyproject``, ``init``, ``package_json``, ``uv_lock_root``, ``pin`` or
    ``regex``) or a bare ``pattern`` with a named ``version`` group.
    """
    config_path = Path(path)
    raw_text = config_path.read_text(encoding="utf-8")
    if config_path.suffix.lower() == ".json":
        data: Any = json.loads(raw_text)
    else:
        data = tomllib.loads(raw_text)
    if not isinstance(data, Mapping):
        raise ValueError("versioning config must be a table/object")
    unknown = sorted(set(data) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ValueError(f"unknown config key(s): {unknown}")
    canonical = data.get("canonical")
    if canonical is not None and not isinstance(canonical, str):
        raise ValueError("config canonical must be a target name string")
    raw_targets = data.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise ValueError("versioning config needs a non-empty targets list")
    targets: list[VersionTarget] = []
    for entry in raw_targets:
        if not isinstance(entry, Mapping):
            raise ValueError("each version target must be a table/object")
        targets.append(_build_config_target(entry))
    resolved_root = Path(root) if root is not None else config_path.resolve().parent
    return VersioningConfig(root=resolved_root, targets=tuple(targets), canonical=canonical)


def _write_changes_file(path: Path, changes: Sequence[VersionChange]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps([asdict(change) for change in changes], indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _read_changes_file(path: Path) -> list[VersionChange]:
    raw: Any = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("changes file must contain a JSON list")
    changes: list[VersionChange] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            raise ValueError("each recorded change must be an object")
        try:
            changes.append(
                VersionChange(
                    target=str(entry["target"]),
                    path=str(entry["path"]),
                    old=str(entry["old"]),
                    new=str(entry["new"]),
                )
            )
        except KeyError as error:
            raise ValueError(f"recorded change is missing {error.args[0]!r}") from error
    return changes


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Version parity, bump and rollback helper.")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("quoin-versioning.toml"),
        help="TOML/JSON target map (default: quoin-versioning.toml)",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="repository root (default: config file's directory)",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("check", help="fail when version sources disagree")
    bump_parser = subcommands.add_parser("bump", help="write one version everywhere")
    bump_parser.add_argument("version", help="version or major|minor|patch")
    bump_parser.add_argument("--dry-run", action="store_true")
    bump_parser.add_argument(
        "--changes",
        type=Path,
        help="write change record JSON here (skipped with --dry-run)",
    )
    rollback_parser = subcommands.add_parser("rollback", help="restore a recorded bump")
    rollback_parser.add_argument("--changes", type=Path, required=True)
    rollback_parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config, root=args.root)
    except (OSError, ValueError) as error:
        print(f"versioning: {error}", file=sys.stderr)
        return 2
    if args.command == "check":
        try:
            problems = check_versions(config.root, config.targets, canonical=config.canonical)
        except ValueError as error:
            print(f"versioning: {error}", file=sys.stderr)
            return 1
        if problems:
            for problem in problems:
                print(problem, file=sys.stderr)
            return 1
        canonical_target = _canonical_target(config.targets, config.canonical)
        version = read_version(config.root, canonical_target)
        print(f"Version parity OK: {version} in every source")
        return 0
    try:
        if args.command == "bump":
            canonical_target = _canonical_target(config.targets, config.canonical)
            current = read_version(config.root, canonical_target)
            resolved = resolve_bump_spec(current, args.version)
            changes = bump_version(
                config.root,
                config.targets,
                resolved,
                canonical=config.canonical,
                dry_run=args.dry_run,
            )
            if args.changes is not None and not args.dry_run:
                _write_changes_file(args.changes, changes)
        else:
            changes = rollback_versions(
                config.root,
                config.targets,
                _read_changes_file(args.changes),
                dry_run=args.dry_run,
            )
    except (OSError, ValueError) as error:
        print(f"versioning: {error}", file=sys.stderr)
        return 2
    for change in changes:
        print(f"{change.target}: {change.old} -> {change.new}")
    if args.dry_run:
        print("(dry run: nothing written)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
