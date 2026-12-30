# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- `testing`: validate the `driver` argument in `normalize_postgres_url` with
  the same `postgresql+<driver>` allowlist as URL schemes.
- `ci_parity`: accept a `jobs:` header with a trailing comment, parsing its
  steps and job defaults as before.
- `ci_parity`: parse every YAML step mapping key order (including `id`, `if`,
  `env`, `shell`, `timeout-minutes` first and bare `-`), block scalar
  indicators/comments, quoted inline scalars, and normalize `.` working
  directories to the repo root; ignore non-step list items outside `steps:`.
  Add `--exclude-name` for documented CI-only steps.
- `versioning`: locate the root `package.json` `version` property structurally
  (nested dependency versions no longer match; missing/multiple root matches
  fail), enforce package token boundaries in `pin_target`, and skip
  `--changes` output during `bump --dry-run`.
- `verify`/`testing`: redact env-prefix values in command echoes and omit raw
  URLs/credentials from errors; allowlist PostgreSQL URL schemes consistently;
  pass the throwaway PostgreSQL password to Docker via environment-only
  `--env POSTGRES_PASSWORD` instead of argv; normalize stripped image input.
- `client`: resolve relative codegen output paths against `CodegenConfig.root`
  consistently across commands and file checks; unwrap array `items` and resolve
  item refs for `allow_list_model` required-field checks.
- `openapi`: validate top-level `security` inherited by operations that omit
  their own `security`.
- `migration_lint`: resolve relative versions/exemptions paths against
  `repo_root` in `MigrationLintConfig` and the CLI, keeping absolute overrides.

## [0.1.0] - 2026-12-30

### Added

- `migration_lint`: shared expand/contract Alembic revision lint (`MIG001`-`MIG009`)
  with waiver pragmas, exemption registry, configurable paths and
  `quoin-migration-lint` CLI.
- `ci_parity`: workflow `run:`/block-scalar parsing, AST `COMMANDS` extraction,
  normalized comparison, required-gate checks, `quoin-ci-parity` CLI and the
  `assert_ci_parity` pytest helper.
- `verify`: `Step`/`StepResult`, cross-platform argv runner, env-prefix parsing,
  digest-pinned throwaway PostgreSQL container context and image helpers.
- `openapi`: deterministic JSON render/check/write, path selection, schema
  pruning, operation-ID/security validation and callback-based export.
- `versioning`: PEP 440/SemVer version helpers, repo-owned target maps,
  check/bump/rollback with atomic writes and `quoin-versioning` CLI.
- `client`: generic codegen invocation/freshness checks, contract-check
  building blocks and wheel/sdist inspection with `quoin-check-wheel` CLI.
- `testing` and optional `pytest_helpers`: destructive-database URL guard,
  PostgreSQL URL normalization and `TRUNCATE` SQL construction.
