"""Generic client tooling helpers: codegen, contract checks and distribution checks.

Client-specific operation registries, wire models and contract policies stay
in each repository. This module centralises the repeated mechanics: invoking
``datamodel-code-generator`` deterministically with isolated ruff formatting,
freshness-checking the generated file, common OpenAPI contract check building
blocks, and wheel/sdist shape inspection.

This module is a stable facade; implementation lives in focused internal
modules.
"""

from __future__ import annotations

from quoin_devtools._client_codegen import (
    DEFAULT_GENERATOR_OPTIONS as DEFAULT_GENERATOR_OPTIONS,
)
from quoin_devtools._client_codegen import (
    DEFAULT_RUFF_LINE_LENGTH as DEFAULT_RUFF_LINE_LENGTH,
)
from quoin_devtools._client_codegen import (
    DEFAULT_RUFF_SELECT as DEFAULT_RUFF_SELECT,
)
from quoin_devtools._client_codegen import (
    CodegenConfig as CodegenConfig,
)
from quoin_devtools._client_codegen import (
    Runner as Runner,
)
from quoin_devtools._client_codegen import (
    _input_argument as _input_argument,
)
from quoin_devtools._client_codegen import (
    _normalized_bytes as _normalized_bytes,
)
from quoin_devtools._client_codegen import (
    _resolve as _resolve,
)
from quoin_devtools._client_codegen import (
    _resolve_output as _resolve_output,
)
from quoin_devtools._client_codegen import (
    _ruff as _ruff,
)
from quoin_devtools._client_codegen import (
    _run_checked as _run_checked,
)
from quoin_devtools._client_codegen import (
    append_all_exports as append_all_exports,
)
from quoin_devtools._client_codegen import (
    build_generator_command as build_generator_command,
)
from quoin_devtools._client_codegen import (
    build_ruff_commands as build_ruff_commands,
)
from quoin_devtools._client_codegen import (
    codegen_main as codegen_main,
)
from quoin_devtools._client_codegen import (
    is_generated_current as is_generated_current,
)
from quoin_devtools._client_codegen import (
    module_class_names as module_class_names,
)
from quoin_devtools._client_codegen import (
    render_generated as render_generated,
)
from quoin_devtools._client_contract import (
    ContractReport as ContractReport,
)
from quoin_devtools._client_contract import (
    _check_root_model as _check_root_model,
)
from quoin_devtools._client_contract import (
    _resolve_schema as _resolve_schema,
)
from quoin_devtools._client_contract import (
    bearer_reachable as bearer_reachable,
)
from quoin_devtools._client_contract import (
    check_generated_model as check_generated_model,
)
from quoin_devtools._client_contract import (
    check_operation_path_parameters as check_operation_path_parameters,
)
from quoin_devtools._client_contract import (
    declared_path_parameters as declared_path_parameters,
)
from quoin_devtools._client_contract import (
    is_root_model as is_root_model,
)
from quoin_devtools._client_contract import (
    model_required_fields as model_required_fields,
)
from quoin_devtools._client_contract import (
    normalize_schema_name as normalize_schema_name,
)
from quoin_devtools._client_contract import (
    path_placeholders as path_placeholders,
)
from quoin_devtools._client_contract import (
    request_schema as request_schema,
)
from quoin_devtools._client_contract import (
    resolve_ref as resolve_ref,
)
from quoin_devtools._client_contract import (
    schema_index as schema_index,
)
from quoin_devtools._client_contract import (
    success_schema as success_schema,
)
from quoin_devtools._client_distribution import (
    _GNU_TAR_MAGIC as _GNU_TAR_MAGIC,
)
from quoin_devtools._client_distribution import (
    _PAX_TYPEFLAGS as _PAX_TYPEFLAGS,
)
from quoin_devtools._client_distribution import (
    _POSIX_TAR_MAGIC as _POSIX_TAR_MAGIC,
)
from quoin_devtools._client_distribution import (
    DEFAULT_FORBIDDEN_SDIST as DEFAULT_FORBIDDEN_SDIST,
)
from quoin_devtools._client_distribution import (
    DEFAULT_FORBIDDEN_WHEEL as DEFAULT_FORBIDDEN_WHEEL,
)
from quoin_devtools._client_distribution import (
    DistributionSpec as DistributionSpec,
)
from quoin_devtools._client_distribution import (
    _check_sdist_headers as _check_sdist_headers,
)
from quoin_devtools._client_distribution import (
    _wheel_metadata as _wheel_metadata,
)
from quoin_devtools._client_distribution import (
    check_distributions as check_distributions,
)
from quoin_devtools._client_distribution import (
    check_sdist as check_sdist,
)
from quoin_devtools._client_distribution import (
    check_wheel as check_wheel,
)
from quoin_devtools._client_distribution import (
    check_wheel_main as check_wheel_main,
)
from quoin_devtools._client_distribution import (
    normalize_distribution_name as normalize_distribution_name,
)
from quoin_devtools._client_distribution import (
    spec_from_pyproject as spec_from_pyproject,
)

if __name__ == "__main__":
    raise SystemExit(check_wheel_main())
