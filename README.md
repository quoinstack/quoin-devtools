# quoin-devtools

Shared development and CI tooling for the Quoin ecosystem's Python
repositories, distributed as `quoin-devtools` with the typed import package
`quoin_devtools`. It consolidates cross-repo dev-only helpers: Alembic
expand/contract migration lint, workflow/local verify parity checks,
cross-platform verify execution and throwaway PostgreSQL provisioning,
deterministic OpenAPI helpers, version parity/bump/rollback, generic client
codegen/contract/distribution helpers, and destructive-database test guards.
Host applications keep their own commands, contracts, path maps and policies;
this package never imports a host app at import time.

## Status

Distributed as `quoin-devtools`; see [CHANGELOG.md](CHANGELOG.md) and the
release tags for version history. Releases are cut from the
`quoin-devtools-v<version>` tag and published by Trusted Publishing from the
protected `pypi-quoin-devtools` environment (ADR 0012).

## Installation

Requires Python >= 3.14 and has zero required runtime dependencies (standard
library only). The distribution is typed (`py.typed`). Install it as a
development dependency:

```sh
uv add --dev quoin-devtools
# or
pip install quoin-devtools
```

The optional `pytest` extra supplies pytest for
`quoin_devtools.pytest_helpers`; projects that already have pytest in their
dev group can import those helpers without installing the extra:

```sh
uv add --dev "quoin-devtools[pytest]"
```

## Usage

### Migration lint

`quoin_devtools.migration_lint` is the shared expand/contract lint for Alembic
revisions (`MIG001`-`MIG009`), preserving AST alias tracking, batch operations,
inspector existence-guard exemptions, line-scoped waiver pragmas and the
`migration_lint_exemptions.toml` registry. Repo paths and waiver locations are
configuration; relative `versions_dir` and exemptions paths resolve against
`repo_root` (explicit absolute overrides are kept):

```sh
quoin-migration-lint --repo-root .                  # default alembic/versions
quoin-migration-lint path/to/alembic/versions --exemptions path/to/registry.toml
```

```python
from pathlib import Path

from quoin_devtools.migration_lint import lint_directory, lint_revision_source

issues = lint_directory(Path("alembic/versions"))
issues = lint_revision_source(source_text, "0001_init.py")
```

### CI parity

`quoin_devtools.ci_parity` parses workflow `run:` values (inline and block
scalars with indicators/comments, quoted inline commands), any step mapping key
order (first key may be `id`, `if`, `env`, `shell`, `timeout-minutes` or a
bare `-`), working directories and jobs, extracts the `COMMANDS` table from a
verify script with `ast` without importing it, and compares normalized sets:

```python
from pathlib import Path

from quoin_devtools.ci_parity import assert_ci_parity, check_ci_parity

report = check_ci_parity(
    [Path(".github/workflows/ci.yml")],
    Path("tools/verify.py"),
    required=["uv lock --check", "uv run pytest -q"],
)
assert_ci_parity([Path(".github/workflows/ci.yml")], Path("tools/verify.py"))
```

The CLI is `quoin-ci-parity --verify tools/verify.py .github/workflows/ci.yml`.
Multiple workflow files, a custom table variable, `--ignore-cwd` and
`--exclude-name` (for documented CI-only steps) are supported.

### Verify runner and PostgreSQL context

`quoin_devtools.verify` supplies `Step`/`StepResult`, cross-platform argv
execution (one logical line at a time, no shell), leading `KEY=value`
env-prefix parsing (values redacted in logs/errors), and a digest-pinned
throwaway PostgreSQL context manager (password passed to Docker via its
environment, never argv; image input is stripped/validated). Repositories keep
their own `COMMANDS` tables local:

```python
from pathlib import Path

from quoin_devtools.verify import Step, parse_steps, postgres_database, run_steps

steps = parse_steps(
    [
        ("Lockfile is current", "uv lock --check"),
        ("Test", "uv run pytest -q"),
    ]
)
with postgres_database(
    "postgres:19-alpine@sha256:...",
    user="app",
    database="app_test",
    scheme="postgresql+asyncpg",
    env_var="APP_TEST_DATABASE_URL",
) as database:
    results = run_steps(
        steps,
        root=Path("."),
        env={"PATH": "/usr/bin", "APP_TEST_DATABASE_URL": database.url},
    )
```

### OpenAPI, versioning and client tooling

`quoin_devtools.openapi` renders deterministic JSON, checks freshness, selects
paths, prunes unreferenced schemas, validates operation IDs and security (inheriting
top-level `security` when an operation omits it), and runs repo-owned
import/bootstrap callbacks:

```python
from pathlib import Path

from quoin_devtools.openapi import export_openapi, select_paths, validate_openapi

status = export_openapi(
    Path("contracts/openapi-v1.json"),
    load_app=lambda: my_app,
    transform=lambda doc: select_paths(doc, excluded_prefix="/internal"),
    check=True,
)
```

`quoin_devtools.versioning` checks, bumps and rolls back versions from a
repo-owned target map (pyproject, `__version__`, `package.json`, `uv.lock`
root entry, exact pins or named-group regexes) with PEP 440/SemVer conversion
and atomic, all-or-nothing writes. `package.json` matching reads/writes only the
root `version` property structurally (nested dependency versions never match),
and pin targets enforce package token boundaries (`foo` never matches
`quoin-foo`). Its `quoin-versioning` CLI reads a small TOML/JSON target config
(or pass `VersionTarget` values from Python); `bump --dry-run --changes PATH`
leaves `PATH` unwritten:

```toml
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
package = "app"
```

`quoin_devtools.client` provides generic `datamodel-code-generator` invocation
and deterministic ruff formatting, generated-file freshness checks (relative
output paths resolve against `CodegenConfig.root`, regardless of process cwd),
`ContractReport`/schema/ref/model-check building blocks (list models unwrap
array item schemas and resolve item refs), and wheel/sdist inspection
(`quoin-check-wheel` reads `pyproject.toml` defaults). Client operation
registries and contracts stay repo-local.

### Testing helpers

`quoin_devtools.testing` has no pytest dependency: destructive-database URL
guards, PostgreSQL URL normalization (allowlisting `postgres`/`postgresql` and
explicit `postgresql+<driver>` schemes; errors omit URL credentials),
database-name parsing and quoted `TRUNCATE` SQL construction.
`quoin_devtools.pytest_helpers` is the optional
pytest-facing wrapper (convert errors to `pytest.UsageError`) and imports
pytest only when imported explicitly:

```python
from quoin_devtools.pytest_helpers import require_destructive_database_url

url = require_destructive_database_url(
    "APP_TEST_DATABASE_URL",
    override_env="APP_TEST_ALLOW_DESTRUCTIVE",
)
```

## Configuration

No environment variables are read at import time. Environment variables are
passed explicitly by callers (database URL variable names, override variable
names, container prefixes, timeout values) through function arguments. There
is no logging configuration and no default secret.

## Links

- Source, issues and releases: <https://github.com/quoinstack/quoin-devtools>
- Changelog: [CHANGELOG.md](CHANGELOG.md)
- License: [LICENSE](LICENSE) (MIT)

## Layout

- `src/quoin_devtools/` -- the typed import package (`py.typed`).
  - `migration_lint.py` -- expand/contract Alembic revision lint + CLI.
  - `ci_parity.py` -- workflow/AST parity parsing, comparison and pytest helper.
  - `verify.py` -- step/result runner, env prefixes, PostgreSQL container context.
  - `openapi.py` -- deterministic OpenAPI shaping, validation and export.
  - `versioning.py` -- version parity, bump and rollback helpers + CLI.
  - `client.py` -- generic codegen, contract-check and wheel/sdist helpers.
  - `testing.py` -- pytest-free destructive database guards and SQL helpers.
  - `pytest_helpers.py` -- optional pytest wrappers.
- `tests/` -- unit, mutation-style and CLI smoke tests.
- `.github/workflows/` -- CI and tag-gated Trusted Publishing.

## Verification

The checks CI runs (see `AGENTS.md` for the authoritative commands):
`uv lock --check`, `uv sync --frozen`, `ruff check`, `ruff format --check`,
`mypy` (strict), `pytest` with branch coverage at or above 95%, and
`uv build` plus a wheel/sdist content inspection.

## License

MIT -- see [LICENSE](LICENSE).
