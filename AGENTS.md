# AGENTS.md

## Purpose

Quoin shared development and CI tooling (distribution `quoin-devtools`, import
package `quoin_devtools`). The package consolidates the dev-only helpers used
by the ecosystem's Python repositories: Alembic migration lint, CI/workflow
parity checks, cross-platform verify runners and throwaway PostgreSQL contexts,
OpenAPI and versioning helpers, client codegen/contract/distribution helpers,
and destructive-database test guards. It stays standalone and never imports a
host application.

## Repository layout

- `src/quoin_devtools/` -- the typed import package (`py.typed`):
  `migration_lint`, `ci_parity`, `verify`, `openapi`, `versioning`, `client`,
  `testing`, and the optional `pytest_helpers` (imports pytest only when
  explicitly imported).
- `tests/` -- pytest suite covering parsing/edge cases, CLI smoke tests,
  mutation-style guard tests and build/publish-facing helpers.
- `pyproject.toml` -- project metadata, console scripts, uv build backend,
  ruff/mypy/pytest and coverage configuration. `uv.lock` is committed and
  generated.
- `.github/workflows/ci.yml` -- reusable CI (also called by the publish gate).
- `.github/workflows/publish.yml` -- tag-gated Trusted Publishing to PyPI.

## Commands

- Lock (offline when needed): `uv lock` / `uv lock --offline`
- Install locked: `uv sync --frozen`
- Tests with branch coverage (floor 95%): `uv run pytest`
- Lint: `uv run ruff check .`
- Format check: `uv run ruff format --check .` (write: `uv run ruff format .`)
- Type check (strict): `uv run mypy`
- Build: `uv build` (inspect `dist/` for forbidden files)
- Everything before a commit: `uv lock --check`, `uv sync --frozen`,
  `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy`,
  `uv run pytest`, `uv build`

## Conventions

- `requires-python >= 3.14`; zero required runtime dependencies -- standard
  library only. `pytest` is an optional extra used only by
  `quoin_devtools.pytest_helpers`; importing `quoin_devtools` or the core
  modules must never import pytest. Never import FastAPI, Starlette, SQLAlchemy,
  Pydantic or any host application at module import time; duck-type optional
  model objects where helpers accept them.
- `migration_lint` preserves the expand/contract rule IDs (`MIG001`-`MIG009`)
  and waiver/exemption semantics verbatim; repo paths and waiver registry
  locations are configuration, never baked-in paths.
- Verify helper modules never own repo `COMMANDS` tables; consumers keep their
  own command lists and use `quoin_devtools.verify` for execution and
  throwaway PostgreSQL provisioning. PostgreSQL container images must be
  digest-pinned; no silent skip when Docker and an env URL are both absent.
- Destructive test helpers refuse non-disposable databases (default name marker
  `_test`, explicit override env) and never print credentials. Passwords and
  configured database URLs stay out of reprs, argv, errors and logs; command
  echoes redact leading env-prefix values.
- OpenAPI helpers shape/render/validate; app-specific import/bootstrap callbacks
  and path allowlists remain repo-owned. Versioning helpers take repo-owned
  target maps. Client tooling keeps operation registries and contracts local.
- Tests are behavioral: every new branch gets a test, not just a coverage hit.
- `uv.lock` is generated: change dependency ranges in `pyproject.toml`, then
  re-lock; never hand-edit it. `.env` files and secrets are never committed.
- Cross-app behavior follows the ecosystem hub's `docs/principles.md`
  (ADR 0011): standalone first, integrate only at the edge over a public
  contract, and record the edge in the hub's `repos.yaml`.
- Distribution follows ADR 0012: public PyPI via Trusted Publishing only,
  tag `quoin-devtools-v<version>` gated on `pyproject.toml`, protected
  `pypi-quoin-devtools` environment, no long-lived tokens.
