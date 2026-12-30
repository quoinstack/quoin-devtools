# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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
