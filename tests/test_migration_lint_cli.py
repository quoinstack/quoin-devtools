"""Migration-lint configuration, repository helper and CLI."""

from __future__ import annotations

from pathlib import Path

import pytest

from quoin_devtools import migration_lint
from quoin_devtools.migration_lint import (
    MigrationLintConfig,
    lint_directory,
    lint_repository,
    lint_revision_source,
    main,
)


def _write_versions(root: Path, body: str = "    pass\n") -> Path:
    versions = root / "alembic" / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    (versions / "0001_test.py").write_text(
        'from alembic import op\nrevision = "0001"\n\n\ndef upgrade() -> None:\n' + body,
        encoding="utf-8",
    )
    return versions


def test_migration_lint_config_defaults_and_explicit() -> None:
    config = MigrationLintConfig(repo_root=Path("/repo"))
    assert config.resolved_versions_dir == Path("/repo/alembic/versions")
    explicit = MigrationLintConfig(
        repo_root=Path("/repo"),
        versions_dir=Path("/custom"),
        exemptions_path=Path("/waivers.toml"),
        exemptions_filename="custom.toml",
    )
    assert explicit.resolved_versions_dir == Path("/custom")


def test_lint_repository_uses_custom_exemption_filename(tmp_path: Path) -> None:
    versions = _write_versions(
        tmp_path,
        "    # migration-lint: waive MIG001 -- unused legacy column\n"
        '    op.drop_column("agents", "legacy")\n',
    )
    config = MigrationLintConfig(repo_root=tmp_path)
    assert lint_repository(config) == []

    _write_versions(
        tmp_path,
        '    op.drop_column("agents", "legacy")\n',
    )
    registry = tmp_path / "alembic" / "custom_exemptions.toml"
    registry.write_text(
        '[[exemptions]]\nfile = "0001_test.py"\nrule = "MIG001"\n'
        'reason = "shipped revision kept for compatibility"\n',
        encoding="utf-8",
    )
    config = MigrationLintConfig(repo_root=tmp_path, exemptions_filename="custom_exemptions.toml")
    assert lint_repository(config) == []
    issues = lint_directory(versions)
    assert [issue.code for issue in issues] == ["MIG001"]


def test_lint_directory_missing_dir_and_syntax_and_no_upgrade(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="versions directory not found"):
        lint_directory(tmp_path / "missing")
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "0001_bad.py").write_text("def upgrade(:\n", encoding="utf-8")
    issues = lint_directory(broken)
    assert [issue.code for issue in issues] == ["SYNTAX"]
    assert issues[0].line == 1
    no_upgrade = lint_revision_source('revision = "0001"\n', "0001.py")
    assert [issue.code for issue in no_upgrade] == ["MIG000"]
    assert str(issues[0]).startswith(str(broken / "0001_bad.py") + ":")
    assert str(no_upgrade[0]) == "0001.py:1: MIG000: revision defines no upgrade() function"


def test_lint_revision_tokenize_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*_args: object, **_kwargs: object):  # type: ignore[no-untyped-def]
        raise migration_lint.tokenize.TokenError("bad", (1, 0))

    monkeypatch.setattr(migration_lint, "_collect_comments", explode)
    issues = lint_revision_source("def upgrade():\n    pass\n", "x.py")
    assert [issue.code for issue in issues] == ["SYNTAX"]
    assert "could not tokenize" in issues[0].message


def test_exemption_registry_validation_errors(tmp_path: Path) -> None:
    versions = _write_versions(tmp_path, '    op.drop_column("agents", "legacy")\n')
    registry = tmp_path / "alembic" / "migration_lint_exemptions.toml"
    # OSError path is covered by a directory passed as the registry file.
    issues = lint_directory(versions, exemptions_path=tmp_path)
    assert any("could not read exemption registry" in issue.message for issue in issues)
    registry.write_text("[[exemptions]\n", encoding="utf-8")
    issues = lint_directory(versions)
    assert any("malformed exemption registry TOML" in issue.message for issue in issues)
    registry.write_text("extra = 1\nexemptions = []\n", encoding="utf-8")
    issues = lint_directory(versions)
    assert any("unknown top-level key" in issue.message for issue in issues)
    registry.write_text("exemptions = 5\n", encoding="utf-8")
    issues = lint_directory(versions)
    assert any("must be a list of tables" in issue.message for issue in issues)
    registry.write_text("exemptions = [1]\n", encoding="utf-8")
    issues = lint_directory(versions)
    assert any("entry 1 must be a table" in issue.message for issue in issues)
    registry.write_text(
        '[[exemptions]]\nfile = "0001_test.py"\nrule = "MIG001"\n', encoding="utf-8"
    )
    issues = lint_directory(versions)
    assert any("exactly file, rule and reason" in issue.message for issue in issues)
    registry.write_text(
        '[[exemptions]]\nfile = "sub/0001_test.py"\nrule = "MIG001"\nreason = "real reason"\n',
        encoding="utf-8",
    )
    issues = lint_directory(versions)
    assert any("revision basename" in issue.message for issue in issues)
    registry.write_text(
        '[[exemptions]]\nfile = "0001_test.py"\nrule = "MIG999"\nreason = "real reason"\n',
        encoding="utf-8",
    )
    issues = lint_directory(versions)
    assert any("not a known migration-lint rule" in issue.message for issue in issues)
    registry.write_text(
        '[[exemptions]]\nfile = "0001_test.py"\nrule = "MIG001"\nreason = "   "\n',
        encoding="utf-8",
    )
    issues = lint_directory(versions)
    assert any("requires a non-blank reason" in issue.message for issue in issues)
    registry.write_text(
        '[[exemptions]]\nfile = "0001_test.py"\nrule = "MIG001"\nreason = "TBD"\n',
        encoding="utf-8",
    )
    issues = lint_directory(versions)
    assert any("reason is a placeholder" in issue.message for issue in issues)


def test_cli_main_success_issue_missing_and_config_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_versions(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert main([]) == 0
    assert "migration-lint: OK" in capsys.readouterr().out
    assert main(["--repo-root", str(tmp_path)]) == 0
    capsys.readouterr()

    _write_versions(tmp_path, '    op.drop_table("legacy")\n')
    assert main([str(tmp_path / "alembic" / "versions")]) == 1
    captured = capsys.readouterr()
    assert "MIG002" in captured.out
    assert "1 issue(s) found" in captured.err

    assert main([str(tmp_path / "absent")]) == 2
    assert "migration-lint:" in capsys.readouterr().err

    # default_versions_dir plus default_exemptions_path arguments.
    assert (
        main(
            [],
            default_versions_dir=tmp_path / "alembic" / "versions",
            default_exemptions_path=tmp_path / "none.toml",
        )
        == 1
    )
    assert "migration-lint:" in capsys.readouterr().err

    registry = tmp_path / "waivers.toml"
    registry.write_text(
        '[[exemptions]]\nfile = "0001_test.py"\nrule = "MIG002"\n'
        'reason = "contract stage shipped deliberately"\n',
        encoding="utf-8",
    )
    assert (
        main(
            [],
            default_versions_dir=tmp_path / "alembic" / "versions",
            default_exemptions_path=registry,
        )
        == 0
    )
    assert "OK" in capsys.readouterr().out
    assert main(["--exemptions", str(registry), str(tmp_path / "alembic" / "versions")]) == 0
    assert (
        main(
            [
                "--exemptions-filename",
                "waivers.toml",
                str(tmp_path / "alembic" / "versions"),
            ]
        )
        == 1
    )
    capsys.readouterr()


def test_relative_versions_and_exemptions_resolve_against_repo_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _write_versions(repo, '    op.drop_column("agents", "legacy")\n')
    registry = repo / "custom" / "waivers.toml"
    registry.parent.mkdir(parents=True)
    registry.write_text(
        '[[exemptions]]\nfile = "0001_test.py"\nrule = "MIG001"\n'
        'reason = "shipped legacy column kept for compatibility"\n',
        encoding="utf-8",
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    config = MigrationLintConfig(
        repo_root=repo,
        versions_dir=Path("alembic/versions"),
        exemptions_path=Path("custom/waivers.toml"),
    )
    assert config.resolved_versions_dir == repo / "alembic" / "versions"
    assert config.resolved_exemptions_path == repo / "custom" / "waivers.toml"
    assert lint_repository(config) == []

    absolute = MigrationLintConfig(
        repo_root=repo,
        versions_dir=repo / "alembic" / "versions",
        exemptions_path=registry,
    )
    assert absolute.resolved_versions_dir == repo / "alembic" / "versions"
    assert absolute.resolved_exemptions_path == registry
    assert lint_repository(absolute) == []

    assert (
        main(
            [
                "--repo-root",
                str(repo),
                "alembic/versions",
                "--exemptions",
                "custom/waivers.toml",
            ]
        )
        == 0
    )
    assert "OK" in capsys.readouterr().out
    assert main(["alembic/versions"]) == 2
    capsys.readouterr()
    assert (
        main(
            ["--repo-root", str(repo), "alembic/versions"],
            default_exemptions_path=Path("custom/waivers.toml"),
        )
        == 0
    )
    capsys.readouterr()
    assert (
        main(
            ["--repo-root", str(repo)],
            default_versions_dir=Path("alembic/versions"),
            default_exemptions_path=Path("custom/waivers.toml"),
        )
        == 0
    )
