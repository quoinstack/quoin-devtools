"""Version parity, bump/rollback, target helpers and CLI config."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from quoin_devtools import versioning
from quoin_devtools.versioning import (
    VersionChange,
    VersionTarget,
    bump_version,
    canonical_pep440,
    check_versions,
    increment_version,
    init_version_target,
    load_config,
    main,
    normalize_semver,
    package_json_target,
    pep440_to_semver,
    pin_target,
    pyproject_target,
    read_version,
    regex_target,
    resolve_bump_spec,
    rollback_versions,
    semver_to_pep440,
    uv_lock_target,
)

_LOCK = (
    'version = 1\nrevision = 3\nrequires-python = ">=3.14"\n\n'
    '[[package]]\nname = "anchor"\nversion = "{version}"\nsource = {{ virtual = "." }}\n'
)


def _targets() -> list[VersionTarget]:
    return [
        pyproject_target(),
        init_version_target("app/__init__.py"),
        package_json_target("web/package.json"),
        uv_lock_target("anchor"),
    ]


def _tree(
    root: Path,
    *,
    pyproject: str = "0.1.0",
    init: str = "0.1.0",
    web: str = "0.1.0",
    lock: str | None = None,
) -> Path:
    (root / "app").mkdir(parents=True)
    (root / "web").mkdir()
    (root / "pyproject.toml").write_text(
        '[tool.other]\nversion = "9.9.9"\n\n[project]\nname = "anchor"\n'
        f'version = "{pyproject}"\nrequires-python = ">=3.14"\n\n[tool.after]\nversion = "8.8.8"\n',
        encoding="utf-8",
    )
    (root / "app" / "__init__.py").write_text(f'__version__ = "{init}"\n', encoding="utf-8")
    (root / "web" / "package.json").write_text(
        f'{{\n  "name": "anchor-web",\n  "version": "{web}"\n}}\n', encoding="utf-8"
    )
    locked = canonical_pep440(pyproject) if lock is None else lock
    (root / "uv.lock").write_text(_LOCK.format(version=locked), encoding="utf-8")
    return root


def test_release_mapping_round_trips() -> None:
    for semver, pep440 in [
        ("0.1.0", "0.1.0"),
        ("0.2.0-alpha.1", "0.2.0a1"),
        ("0.3.0-beta.2", "0.3.0b2"),
        ("1.0.0-rc.3", "1.0.0rc3"),
    ]:
        assert semver_to_pep440(semver) == pep440
        assert pep440_to_semver(pep440) == semver


@pytest.mark.parametrize(
    "spelling",
    [
        "0.2.0a1",
        "0.2.0-alpha.1",
        "0.2.0.alpha.1",
        "0.2.0_alpha_1",
        "0.2.0-alpha1",
        "v0.2.0-alpha.1",
    ],
)
def test_pep440_prerelease_spellings_canonicalize(spelling: str) -> None:
    assert canonical_pep440(spelling) == "0.2.0a1"
    assert pep440_to_semver(spelling) == "0.2.0-alpha.1"


def test_pep440_implicit_prerelease_number_is_zero() -> None:
    assert canonical_pep440("0.2.0-beta") == "0.2.0b0"
    assert pep440_to_semver("0.2.0-beta") == "0.2.0-beta.0"


def test_unsupported_versions_are_rejected() -> None:
    for bad in ("1.2", "v1.2.3", "1.2.3-alpha", "1.2.3-alpha.01", "1.2.3-dev.1"):
        with pytest.raises(ValueError):
            semver_to_pep440(bad)
    for bad in ("1.2", "1.2.3.post1", "1.2.3.dev1", "1.2.3+local", "1.2.3-final.1"):
        with pytest.raises(ValueError):
            pep440_to_semver(bad)
    with pytest.raises(ValueError):
        normalize_semver("0.2.0a1")


def test_increment_and_resolve_bump_spec() -> None:
    assert increment_version("1.2.3", "major") == "2.0.0"
    assert increment_version("1.2.3", "minor") == "1.3.0"
    assert increment_version("1.2.3", "patch") == "1.2.4"
    assert increment_version("1.2.3-alpha.1", "patch") == "1.2.4"
    with pytest.raises(ValueError):
        increment_version("1.2.3", "build")
    with pytest.raises(ValueError):
        increment_version("bad", "patch")
    assert resolve_bump_spec("1.2.3", "minor") == "1.3.0"
    assert resolve_bump_spec("1.2.3", " 0.2.0-alpha.1 ") == "0.2.0-alpha.1"
    with pytest.raises(ValueError):
        resolve_bump_spec("1.2.3", "nope")


def test_check_passes_when_sources_agree(tmp_path: Path) -> None:
    tree = _tree(
        tmp_path,
        pyproject="0.2.0-alpha.1",
        init="0.2.0-alpha.1",
        web="0.2.0-alpha.1",
        lock="0.2.0a1",
    )
    assert check_versions(tree, _targets()) == []


def test_check_reports_each_divergent_mirror(tmp_path: Path) -> None:
    tree = _tree(tmp_path, pyproject="0.2.0a1", init="0.1.0", web="0.3.0")
    problems = check_versions(tree, _targets())
    assert len(problems) == 2
    assert any(problem.startswith("app/__init__.py: 0.1.0") for problem in problems)
    assert any(problem.startswith("web/package.json: 0.3.0") for problem in problems)


def test_check_rejects_a_non_semver_mirror_and_missing_files(tmp_path: Path) -> None:
    tree = _tree(tmp_path, web="0.2.0a1")
    problems = check_versions(tree, _targets())
    assert problems and "web/package.json" in problems[0]
    (tree / "app" / "__init__.py").unlink()
    problems = check_versions(tree, _targets())
    assert any("app/__init__.py" in problem for problem in problems)


def test_check_reports_stale_lockfile_and_invalid_canonical(tmp_path: Path) -> None:
    tree = _tree(
        tmp_path,
        pyproject="0.2.0a1",
        init="0.2.0-alpha.1",
        web="0.2.0-alpha.1",
        lock="0.1.0",
    )
    problems = check_versions(tree, _targets())
    assert len(problems) == 1
    assert problems[0].startswith("uv.lock: 0.1.0 != 0.2.0a1")
    tree2 = tmp_path / "bad"
    tree2.mkdir()
    _tree(tree2, pyproject="0.2.0.post1", lock="0.2.0")
    problems = check_versions(tree2, _targets())
    assert len(problems) == 1
    assert problems[0].startswith("pyproject.toml:")


def test_check_reports_invalid_pep440_mirror_and_literal_mismatch(tmp_path: Path) -> None:
    tree = _tree(tmp_path)
    (tree / "uv.lock").write_text(_LOCK.format(version="not-a-version"), encoding="utf-8")
    pin_file = tree / "pyproject.toml"
    pin_file.write_text(
        pin_file.read_text(encoding="utf-8") + 'dependencies = ["pkg==0.0.9"]\n',
        encoding="utf-8",
    )
    targets = [*_targets(), pin_target("pyproject.toml", "pkg")]
    problems = check_versions(tree, targets)
    assert any(
        "uv.lock:" in problem and "not a supported PEP 440" in problem for problem in problems
    )
    assert any(problem.startswith("pyproject.toml (pkg pin): 0.0.9") for problem in problems)


def test_target_helpers_patterns(tmp_path: Path) -> None:
    target = pyproject_target(name="proj")
    assert target.section == "project" and target.name == "proj"
    assert package_json_target().format == "semver"
    assert init_version_target().format == "semver"
    pin = pin_target("deps.toml", "my-pkg")
    assert pin.format == "literal" and "my\\-pkg" in pin.pattern
    lock = uv_lock_target("anchor")
    assert "anchor" in lock.pattern
    custom = regex_target("c", "f.txt", r"v=(?P<version>\d+\.\d+)", format="literal")
    assert custom.name == "c"
    with pytest.raises(ValueError):
        VersionTarget("x", "f", "p", format="bad")  # type: ignore[arg-type]


def test_read_version_errors_and_section_bounds(tmp_path: Path) -> None:
    path = tmp_path / "file.toml"
    path.write_text('[project]\nversion = "1.0.0"\n[other]\nversion = "2.0.0"\n', encoding="utf-8")
    target = pyproject_target("file.toml")
    assert read_version(tmp_path, target) == "1.0.0"
    assert check_versions(tmp_path, [target]) == []
    missing_section = VersionTarget(
        "missing-section",
        "file.toml",
        r'version\s*=\s*"(?P<version>[^"]+)"',
        section="nope",
    )
    with pytest.raises(ValueError, match=r"section \[nope\] not found"):
        read_version(tmp_path, missing_section)
    missing_match = VersionTarget(
        "missing-match",
        "file.toml",
        r'other\s*=\s*"(?P<version>[^"]+)"',
        section="project",
    )
    with pytest.raises(ValueError, match=r"no version match found in section \[project\]"):
        read_version(tmp_path, missing_match)
    duplicate = VersionTarget("dup", "file.toml", r'(?m)^version\s*=\s*"(?P<version>[^"]+)"')
    with pytest.raises(ValueError, match="matched 2 times"):
        read_version(tmp_path, duplicate)
    bad_pattern = VersionTarget("bad", "file.toml", "(")
    with pytest.raises(ValueError, match="invalid version pattern"):
        read_version(tmp_path, bad_pattern)
    no_group = VersionTarget("nogroup", "file.toml", "version")
    with pytest.raises(ValueError, match=r"must contain a \(\?P<version>"):
        read_version(tmp_path, no_group)
    optional = VersionTarget("opt", "opt.txt", r"zzz(?P<version>x)?")
    optional_path = tmp_path / "opt.txt"
    optional_path.write_text("zzz\n", encoding="utf-8")
    with pytest.raises(ValueError, match="captured no value"):
        read_version(tmp_path, optional)


def test_bump_writes_every_source_and_preserves_pyproject_context(tmp_path: Path) -> None:
    tree = _tree(tmp_path)
    changes = bump_version(tree, _targets(), "0.2.0-alpha.1")
    assert changes == [
        VersionChange("pyproject.toml", "pyproject.toml", "0.1.0", "0.2.0a1"),
        VersionChange("app/__init__.py", "app/__init__.py", "0.1.0", "0.2.0-alpha.1"),
        VersionChange("web/package.json", "web/package.json", "0.1.0", "0.2.0-alpha.1"),
        VersionChange("uv.lock", "uv.lock", "0.1.0", "0.2.0a1"),
    ]
    assert read_version(tree, pyproject_target()) == "0.2.0a1"
    assert read_version(tree, uv_lock_target("anchor")) == "0.2.0a1"
    assert check_versions(tree, _targets()) == []
    pyproject = (tree / "pyproject.toml").read_text(encoding="utf-8")
    assert '[tool.other]\nversion = "9.9.9"' in pyproject
    assert '[tool.after]\nversion = "8.8.8"' in pyproject
    assert '"name": "anchor-web"' in (tree / "web" / "package.json").read_text(encoding="utf-8")


def test_bump_dry_run_writes_nothing(tmp_path: Path) -> None:
    tree = _tree(tmp_path)
    changes = bump_version(tree, _targets(), "0.2.0-beta.1", dry_run=True)
    assert [change.new for change in changes] == [
        "0.2.0b1",
        "0.2.0-beta.1",
        "0.2.0-beta.1",
        "0.2.0b1",
    ]
    assert check_versions(tree, _targets()) == []


def test_bump_rejects_invalid_version_and_canonical_choice(tmp_path: Path) -> None:
    tree = _tree(tmp_path)
    with pytest.raises(ValueError):
        bump_version(tree, _targets(), "1.0")
    assert read_version(tree, pyproject_target()) == "0.1.0"
    with pytest.raises(ValueError, match="canonical target"):
        bump_version(tree, _targets(), "0.2.0", canonical="missing")
    with pytest.raises(ValueError, match="at least one"):
        bump_version(tree, [], "0.2.0")
    with pytest.raises(ValueError, match="unique"):
        bump_version(tree, [pyproject_target(), pyproject_target()], "0.2.0")


def test_bump_preserves_crlf_comments_and_permissions(tmp_path: Path) -> None:
    tree = _tree(tmp_path)
    pyproject = tree / "pyproject.toml"
    pyproject.write_bytes(b'[project]\r\nname = "anchor"\r\nversion = "0.1.0"  # keep me\r\n')
    os.chmod(pyproject, 0o640)
    (tree / "app" / "__init__.py").write_bytes(b'__version__ = "0.1.0"  # keep\r\n')
    (tree / "uv.lock").write_bytes(_LOCK.format(version="0.1.0").replace("\n", "\r\n").encode())
    bump_version(tree, _targets(), "0.2.0-alpha.1")
    data = pyproject.read_bytes()
    assert b'version = "0.2.0a1"  # keep me\r\n' in data
    assert b"\n" not in data.replace(b"\r\n", b"")
    assert os.stat(pyproject).st_mode & 0o777 == 0o640
    assert (
        tree / "app" / "__init__.py"
    ).read_bytes() == b'__version__ = "0.2.0-alpha.1"  # keep\r\n'
    assert (tree / "uv.lock").read_bytes() == (
        _LOCK.format(version="0.2.0a1").replace("\n", "\r\n").encode()
    )


def test_bump_handles_minified_package_json(tmp_path: Path) -> None:
    tree = _tree(tmp_path)
    (tree / "web" / "package.json").write_text(
        '{"name":"anchor-web","version":"0.1.0","private":true}', encoding="utf-8"
    )
    bump_version(tree, _targets(), "0.2.0-beta.1")
    assert read_version(tree, package_json_target()) == "0.2.0-beta.1"
    assert (tree / "web" / "package.json").read_text(encoding="utf-8") == (
        '{"name":"anchor-web","version":"0.2.0-beta.1","private":true}'
    )


def test_bump_updates_multiple_targets_in_one_file(tmp_path: Path) -> None:
    tree = _tree(tmp_path)
    pyproject = tree / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8") + '\n[tool.deps]\nvalue = "pkg==0.1.0"\n',
        encoding="utf-8",
    )
    targets = [*_targets(), pin_target("pyproject.toml", "pkg")]
    changes = bump_version(tree, targets, "0.2.0")
    assert changes[-1].new == "0.2.0"
    assert 'value = "pkg==0.2.0"' in pyproject.read_text(encoding="utf-8")
    assert check_versions(tree, targets) == []


def test_bump_fails_as_a_whole_when_target_missing_or_ambiguous(tmp_path: Path) -> None:
    tree = _tree(tmp_path)
    (tree / "app" / "__init__.py").write_text("# no version here\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no version match"):
        bump_version(tree, _targets(), "0.2.0-alpha.1")
    assert read_version(tree, pyproject_target()) == "0.1.0"

    tree2 = tmp_path / "second"
    tree2.mkdir()
    _tree(tree2)
    (tree2 / "app" / "__init__.py").write_text(
        '__version__ = "0.1.0"\n__version__ = "0.1.0"\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="matched 2 times"):
        bump_version(tree2, _targets(), "0.2.0")


def test_bump_failure_rolls_back_already_written_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = _tree(tmp_path)
    real_write = versioning._write_text_atomic
    calls = 0

    def flaky_write(path: Path, text: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("disk full")
        real_write(path, text)

    monkeypatch.setattr(versioning, "_write_text_atomic", flaky_write)
    with pytest.raises(OSError, match="disk full"):
        bump_version(tree, _targets(), "0.2.0")
    monkeypatch.setattr(versioning, "_write_text_atomic", real_write)
    assert check_versions(tree, _targets()) == []
    assert read_version(tree, pyproject_target()) == "0.1.0"


def test_rollback_restores_changes_and_refuses_drift(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = _tree(tmp_path)
    changes = bump_version(tree, _targets(), "0.2.0-alpha.1")
    dry = rollback_versions(tree, _targets(), changes, dry_run=True)
    assert [change.new for change in dry] == ["0.1.0", "0.1.0", "0.1.0", "0.1.0"]
    assert read_version(tree, pyproject_target()) == "0.2.0a1"
    restored = rollback_versions(tree, _targets(), changes)
    assert restored[0] == VersionChange("pyproject.toml", "pyproject.toml", "0.2.0a1", "0.1.0")
    assert check_versions(tree, _targets()) == []
    with pytest.raises(ValueError, match="does not match expected"):
        rollback_versions(tree, _targets(), changes)
    with pytest.raises(ValueError, match="unknown target"):
        rollback_versions(
            tree,
            _targets(),
            [VersionChange("missing", "x", "a", "b")],
        )


def test_rollback_failure_rolls_back_partial_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = _tree(tmp_path)
    changes = bump_version(tree, _targets(), "0.2.0")
    real_write = versioning._write_text_atomic
    calls = 0

    def flaky_write(path: Path, text: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("cannot write")
        real_write(path, text)

    monkeypatch.setattr(versioning, "_write_text_atomic", flaky_write)
    with pytest.raises(OSError, match="cannot write"):
        rollback_versions(tree, _targets(), changes)
    monkeypatch.setattr(versioning, "_write_text_atomic", real_write)
    assert read_version(tree, pyproject_target()) == "0.2.0"
    assert check_versions(tree, _targets()) == []


def _write_config(tmp_path: Path) -> Path:
    config = tmp_path / "quoin-versioning.toml"
    config.write_text(
        """\
canonical = "pyproject.toml"

[[targets]]
kind = "pyproject"
path = "pyproject.toml"

[[targets]]
kind = "init"
path = "app/__init__.py"

[[targets]]
kind = "package_json"
path = "web/package.json"

[[targets]]
kind = "uv_lock_root"
path = "uv.lock"
package = "anchor"

[[targets]]
kind = "pin"
path = "deps.txt"
package = "pkg"
name = "pin"

[[targets]]
kind = "regex"
name = "custom"
path = "custom.txt"
pattern = 'v=(?P<version>[^\\n]+)'
format = "literal"
section = "meta"
""",
        encoding="utf-8",
    )
    return config


def test_load_config_supports_all_target_kinds_and_json(tmp_path: Path) -> None:
    (tmp_path / "deps.txt").write_text("pkg==0.1.0\n", encoding="utf-8")
    (tmp_path / "custom.txt").write_text("[meta]\nv=0.1.0\n", encoding="utf-8")
    _tree(tmp_path)
    config = load_config(_write_config(tmp_path))
    assert config.root == tmp_path.resolve()
    assert config.canonical == "pyproject.toml"
    assert [target.name for target in config.targets] == [
        "pyproject.toml",
        "app/__init__.py",
        "web/package.json",
        "uv.lock",
        "pin",
        "custom",
    ]
    assert config.targets[4].format == "literal"
    assert config.targets[5].section == "meta"
    assert check_versions(config.root, config.targets, canonical=config.canonical) == []

    json_config = tmp_path / "config.json"
    json_config.write_text(
        json.dumps(
            {"targets": [{"kind": "regex", "path": "custom.txt", "pattern": "v=(?P<version>.*)"}]}
        ),
        encoding="utf-8",
    )
    loaded = load_config(json_config, root=tmp_path)
    assert loaded.targets[0].name == "custom.txt"
    assert loaded.targets[0].format == "pep440"


def test_load_config_reports_validation_errors(tmp_path: Path) -> None:
    def load(text: str) -> None:
        path = tmp_path / "c.toml"
        path.write_text(text, encoding="utf-8")
        load_config(path, root=tmp_path)

    with pytest.raises(ValueError, match="unknown config key"):
        load("other = 1\ntargets = []\n")
    with pytest.raises(ValueError, match="non-empty targets"):
        load("targets = []\n")
    with pytest.raises(ValueError, match="targets list"):
        load("targets = 5\n")
    with pytest.raises(ValueError, match="must be a table/object"):
        load("targets = [1]\n")
    with pytest.raises(ValueError, match="canonical"):
        load('canonical = 1\ntargets = [{kind = "pyproject"}]\n')
    with pytest.raises(ValueError, match="unknown target key"):
        load('targets = [{kind = "pyproject", extra = 1}]\n')
    with pytest.raises(ValueError, match="non-empty path"):
        load('targets = [{kind = "pyproject"}]\n')
    with pytest.raises(ValueError, match="name must be a string"):
        load('targets = [{kind = "pyproject", path = "x", name = 1}]\n')
    with pytest.raises(ValueError, match="needs kind or pattern"):
        load('targets = [{path = "x"}]\n')
    with pytest.raises(ValueError, match="unknown version format"):
        load('targets = [{kind = "pyproject", path = "x", format = "bad"}]\n')
    with pytest.raises(ValueError, match="needs a package"):
        load('targets = [{kind = "uv_lock_root", path = "x"}]\n')
    with pytest.raises(ValueError, match="needs a pattern"):
        load('targets = [{kind = "regex", path = "x"}]\n')
    with pytest.raises(ValueError, match="section must be a string"):
        load('targets = [{kind = "regex", path = "x", pattern = "p", section = 1}]\n')
    with pytest.raises(ValueError, match="unknown version target kind"):
        load('targets = [{kind = "mystery", path = "x"}]\n')


def test_main_check_bump_rollback_and_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = _tree(tmp_path)
    (tree / "deps.txt").write_text("pkg==0.1.0\n", encoding="utf-8")
    (tree / "custom.txt").write_text("[meta]\nv=0.1.0\n", encoding="utf-8")
    config = _write_config(tmp_path)
    assert main(["--config", str(config), "check"]) == 0
    assert "Version parity OK" in capsys.readouterr().out

    changes_path = tmp_path / "changes.json"
    assert main(["--config", str(config), "bump", "0.2.0", "--changes", str(changes_path)]) == 0
    out = capsys.readouterr().out
    assert "pyproject.toml: 0.1.0 -> 0.2.0" in out
    recorded = json.loads(changes_path.read_text(encoding="utf-8"))
    assert recorded[0]["new"] == "0.2.0"
    assert main(["--config", str(config), "check"]) == 0
    capsys.readouterr()

    assert main(["--config", str(config), "rollback", "--changes", str(changes_path)]) == 0
    assert "pyproject.toml: 0.2.0 -> 0.1.0" in capsys.readouterr().out
    assert main(["--config", str(config), "check"]) == 0
    capsys.readouterr()

    assert main(["--config", str(config), "bump", "minor", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "dry run" in out
    assert main(["--config", str(config), "check"]) == 0
    capsys.readouterr()

    # Invalid version spec is an error (2).
    assert main(["--config", str(config), "bump", "bad"]) == 2
    assert "versioning:" in capsys.readouterr().err
    # Partial canonical resolution errors are reported as 2 in bump.
    (tree / "pyproject.toml").write_text('[project]\nname="anchor"\n', encoding="utf-8")
    assert main(["--config", str(config), "bump", "0.2.0"]) == 2
    assert "versioning:" in capsys.readouterr().err


def test_main_covers_missing_config_and_bad_changes_and_check_failures(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--config", str(tmp_path / "missing.toml"), "check"]) == 2
    assert "versioning:" in capsys.readouterr().err

    tree = _tree(tmp_path)
    config = _write_config(tmp_path)
    (tree / "deps.txt").write_text("pkg==0.1.0\n", encoding="utf-8")
    (tree / "custom.txt").write_text("[meta]\nv=0.1.0\n", encoding="utf-8")
    assert main(["--config", str(config), "check"]) == 0
    capsys.readouterr()
    (tree / "deps.txt").write_text("pkg==9.9.9\n", encoding="utf-8")
    assert main(["--config", str(config), "check"]) == 1
    assert capsys.readouterr().err
    # Missing canonical version in check returns 1.
    (tree / "pyproject.toml").write_text("[project]\nname='anchor'\n", encoding="utf-8")
    assert main(["--config", str(config), "check"]) == 1
    assert capsys.readouterr().err
    # Bad changes file.
    bad_changes = tmp_path / "bad.json"
    bad_changes.write_text('{"not": "a list"}', encoding="utf-8")
    assert main(["--config", str(config), "rollback", "--changes", str(bad_changes)]) == 2
    assert "versioning:" in capsys.readouterr().err
    bad_changes.write_text('[{"target": "x"}]', encoding="utf-8")
    assert main(["--config", str(config), "rollback", "--changes", str(bad_changes)]) == 2
    bad_changes.write_text("[1]", encoding="utf-8")
    assert main(["--config", str(config), "rollback", "--changes", str(bad_changes)]) == 2
    # Missing changes file.
    assert main(["--config", str(config), "rollback", "--changes", str(tmp_path / "none")]) == 2


def test_package_json_target_matches_only_root_version(tmp_path: Path) -> None:
    (tmp_path / "web").mkdir()
    path = tmp_path / "web" / "package.json"
    path.write_text(
        "{\n"
        '  "name": "app",\n'
        '  "version": "0.1.0",\n'
        '  "dependencies": {\n'
        '    "nested": {"version": "9.9.9"}\n'
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    target = package_json_target()
    assert read_version(tmp_path, target) == "0.1.0"
    changes = bump_version(tmp_path, [target], "0.2.0-beta.1")
    assert changes[0].old == "0.1.0"
    assert changes[0].new == "0.2.0-beta.1"
    text = path.read_text(encoding="utf-8")
    assert '"version": "0.2.0-beta.1"' in text
    assert '"nested": {"version": "9.9.9"}' in text
    assert read_version(tmp_path, target) == "0.2.0-beta.1"

    # Root-only version is required even when nested dependency versions exist.
    path.write_text(
        '{"name": "app", "dependencies": {"x": {"version": "1.0.0"}}}', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="no root JSON property 'version'"):
        read_version(tmp_path, target)
    path.write_text('{"version": "0.1.0", "version": "0.2.0"}', encoding="utf-8")
    with pytest.raises(ValueError, match="matched 2 times"):
        read_version(tmp_path, target)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[]", "root of package.json is not a JSON object"),
        ("{}", "no root JSON property 'version'"),
        ('{"version": 1}', "is not a string"),
        ('{"version" "0.1.0"}', "expected ':'"),
        ('{"version": }', "invalid JSON value"),
        ('{"version": "0.1.0" "name": "x"}', "malformed JSON object"),
        ('{"name": "x",}', "malformed JSON object"),
        ('{"version": "0.1.0"} trailing', "malformed JSON document"),
        ('{"name": }', "invalid JSON value"),
        ("{", "invalid JSON"),
    ],
)
def test_package_json_target_reports_malformed_documents(
    tmp_path: Path, text: str, message: str
) -> None:
    (tmp_path / "package.json").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        read_version(tmp_path, package_json_target("package.json"))


def test_pin_target_requires_package_token_boundaries(tmp_path: Path) -> None:
    path = tmp_path / "deps.txt"
    path.write_text(
        "quoin-foo==1.2.3\nmyfoo==1.2.3\nfoo-bar==1.2.3\nfoo==0.1.0)\n",
        encoding="utf-8",
    )
    target = pin_target("deps.txt", "foo")
    assert read_version(tmp_path, target) == "0.1.0"
    bump_version(tmp_path, [target], "0.2.0")
    updated = path.read_text(encoding="utf-8")
    assert "foo==0.2.0)" in updated
    assert "quoin-foo==1.2.3" in updated
    assert "myfoo==1.2.3" in updated
    assert "foo-bar==1.2.3" in updated

    path.write_text("quoin-foo==1.2.3\nmyfoo==1.2.3\nfoo-bar==1.2.3\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no version match"):
        read_version(tmp_path, target)

    path.write_text('"FOO==1.0.0"\n"quoin-foo==1.0.0"\n', encoding="utf-8")
    assert read_version(tmp_path, target) == "1.0.0"


def test_dry_run_does_not_write_changes_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = _tree(tmp_path)
    (tree / "deps.txt").write_text("pkg==0.1.0\n", encoding="utf-8")
    (tree / "custom.txt").write_text("[meta]\nv=0.1.0\n", encoding="utf-8")
    config = _write_config(tmp_path)
    dry_changes = tmp_path / "dry-changes.json"
    assert (
        main(
            [
                "--config",
                str(config),
                "bump",
                "0.2.0",
                "--dry-run",
                "--changes",
                str(dry_changes),
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "(dry run: nothing written)" in captured.out
    assert not dry_changes.exists()
    assert main(["--config", str(config), "check"]) == 0
    capsys.readouterr()

    changes_path = tmp_path / "changes.json"
    assert main(["--config", str(config), "bump", "0.2.0", "--changes", str(changes_path)]) == 0
    assert changes_path.is_file()
    assert json.loads(changes_path.read_text(encoding="utf-8"))[0]["new"] == "0.2.0"
