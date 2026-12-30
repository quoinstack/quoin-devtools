"""Generic client tooling: codegen, contract checks and distribution checks."""

from __future__ import annotations

import gzip
import io
import tarfile
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from quoin_devtools import client
from quoin_devtools.client import (
    DEFAULT_GENERATOR_OPTIONS,
    CodegenConfig,
    ContractReport,
    DistributionSpec,
    append_all_exports,
    bearer_reachable,
    build_generator_command,
    build_ruff_commands,
    check_distributions,
    check_generated_model,
    check_operation_path_parameters,
    check_sdist,
    check_wheel,
    check_wheel_main,
    codegen_main,
    declared_path_parameters,
    is_generated_current,
    is_root_model,
    model_required_fields,
    module_class_names,
    normalize_distribution_name,
    normalize_schema_name,
    path_placeholders,
    render_generated,
    request_schema,
    resolve_ref,
    schema_index,
    spec_from_pyproject,
    success_schema,
)

PACKAGE = "quoin_devtools"
DIST = "quoin-devtools"
VERSION = "0.1.0"


def _config(tmp_path: Path, **overrides: Any) -> CodegenConfig:
    inputs = {
        "root": tmp_path,
        "input_path": Path("contracts/openapi.json"),
        "output_path": Path("src") / PACKAGE / "models" / "_generated.py",
    }
    inputs.update(overrides)
    return CodegenConfig(**inputs)


def test_generator_and_ruff_command_construction(tmp_path: Path) -> None:
    config = _config(tmp_path)
    output = tmp_path / "out.py"
    assert build_generator_command(config, output, python_executable="py") == [
        "py",
        "-m",
        "datamodel_code_generator",
        "--input",
        "contracts/openapi.json",
        *DEFAULT_GENERATOR_OPTIONS,
        "--output",
        str(output),
    ]
    outside = tmp_path.parent / "elsewhere.json"
    outside_config = _config(tmp_path, input_path=outside)
    assert build_generator_command(outside_config, output)[4] == outside.as_posix()

    commands = build_ruff_commands(config, output)
    assert len(commands) == 3
    assert commands[0][-3:] == ["--line-length", "100", str(output)]
    assert commands[1][1:3] == ["-m", "ruff"]
    assert "check" in commands[1] and "--fix" in commands[1]
    assert commands[1][-1] == str(output)

    configured = _config(
        tmp_path,
        ruff_line_length=88,
        ruff_select="E,F",
        ruff_target_version="py314",
        ruff_ignore=("E501",),
        ruff_unsafe_fixes=True,
        ruff_module="custom_ruff",
    )
    check_cmd = build_ruff_commands(configured, output)[1]
    assert "custom_ruff" in check_cmd
    assert "--unsafe-fixes" in check_cmd
    assert "--target-version" in check_cmd and "py314" in check_cmd
    assert "88" in check_cmd
    assert "E,F" in check_cmd
    assert "--ignore" in check_cmd and "E501" in check_cmd


def test_module_class_names_and_append_all_exports(tmp_path: Path) -> None:
    source = "class B: ...\nclass A: ...\nvalue = 1\n"
    assert module_class_names(source) == ["A", "B"]
    path = tmp_path / "models.py"
    path.write_text(source, encoding="utf-8")
    append_all_exports(path)
    text = path.read_text(encoding="utf-8")
    assert "__all__ = [" in text and '"A",' in text and '"B",' in text
    assert text.index('"A"') < text.index('"B"')


def test_render_generated_and_fake_runner(tmp_path: Path) -> None:
    input_path = tmp_path / "contracts" / "openapi.json"
    input_path.parent.mkdir()
    input_path.write_text("{}", encoding="utf-8")
    commands: list[list[str]] = []

    def fake_run(argv: list[str], *, cwd: Path, check: bool = False) -> Any:
        commands.append(argv)
        if "--output" in argv:
            output = Path(argv[argv.index("--output") + 1])
            output.write_text("class B: ...\nclass A: ...\n", encoding="utf-8")
        return SimpleNamespace(returncode=0)

    config = _config(tmp_path, append_all=True)
    output = tmp_path / "out.py"
    render_generated(config, output, runner=fake_run)
    assert output.read_text(encoding="utf-8").rstrip().endswith("]")
    assert '"A"' in output.read_text(encoding="utf-8")
    assert len(commands) == 5
    assert "datamodel_code_generator" in commands[0]
    assert commands[1][-3:] == ["--line-length", "100", str(output)]
    assert "check" in commands[2]

    no_append = _config(tmp_path)
    output2 = tmp_path / "out2.py"
    commands.clear()
    render_generated(no_append, output2, runner=fake_run)
    assert len(commands) == 4
    assert "__all__" not in output2.read_text(encoding="utf-8")


def test_render_generated_errors(tmp_path: Path) -> None:
    config = _config(tmp_path)
    with pytest.raises(FileNotFoundError, match="OpenAPI input not found"):
        render_generated(config, tmp_path / "out.py", runner=lambda *a, **k: None)
    input_path = tmp_path / "contracts" / "openapi.json"
    input_path.parent.mkdir()
    input_path.write_text("{}", encoding="utf-8")

    def failing_run(argv: list[str], *, cwd: Path, check: bool = False) -> Any:
        return SimpleNamespace(returncode=2)

    with pytest.raises(Exception) as exc:
        render_generated(config, tmp_path / "out.py", runner=failing_run)
    assert isinstance(exc.value, Exception)


def test_is_generated_current_and_codegen_main(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    input_path = tmp_path / "contracts" / "openapi.json"
    input_path.parent.mkdir()
    input_path.write_text("{}", encoding="utf-8")
    config = _config(tmp_path)
    output = tmp_path / "generated.py"
    content = {"value": "class A: ...\n"}

    def fake_run(argv: list[str], *, cwd: Path, check: bool = False) -> Any:
        if "--output" in argv:
            target = Path(argv[argv.index("--output") + 1])
            target.write_text(content["value"], encoding="utf-8")
        return SimpleNamespace(returncode=0)

    assert is_generated_current(config, output, runner=fake_run) is False
    output.write_text(content["value"], encoding="utf-8")
    assert is_generated_current(config, output, runner=fake_run) is True
    output.write_bytes(content["value"].replace("\n", "\r\n").encode("utf-8"))
    assert is_generated_current(config, output, runner=fake_run) is True
    content["value"] = "class B: ...\n"
    assert is_generated_current(config, output, runner=fake_run) is False

    def fake_render(config_arg: CodegenConfig, output_arg: Path, **_: Any) -> None:
        Path(output_arg).write_text(content["value"], encoding="utf-8")

    monkeypatch.setattr(client, "render_generated", fake_render)
    assert codegen_main(config, ["--output", str(output)]) == 0
    assert "generated" in capsys.readouterr().out
    monkeypatch.setattr(client, "is_generated_current", lambda *a, **k: False)
    assert codegen_main(config, ["--output", str(output), "--check"]) == 1
    assert "stale" in capsys.readouterr().err
    monkeypatch.setattr(client, "is_generated_current", lambda *a, **k: True)
    assert codegen_main(config, ["--output", str(output), "--check"]) == 0
    assert "is current" in capsys.readouterr().out


def test_contract_report_and_openapi_primitives() -> None:
    report = ContractReport(
        registered=2,
        typed=frozenset({"a"}),
        failures=["bad"],
        warnings=["warn"],
        metrics={"bearer": 2},
    )
    assert not report.ok
    rendered = report.render("My API")
    assert "My API" in rendered
    assert "registered operations: 2 (typed resource methods: 1)" in rendered
    assert "bearer: 2" in rendered
    assert "warning: warn" in rendered
    assert "failure: bad" in rendered
    assert "1 failure(s), 1 warning(s)" in rendered
    assert ContractReport().ok

    assert normalize_schema_name("Foo-Bar.Baz") == "FooBarBaz"
    assert normalize_distribution_name("Quoin_DevTools") == "quoin_devtools"
    index = schema_index({"Foo-Bar": {"type": "object"}, "skip": 1, "other": {}})
    assert set(index) == {"FooBar", "other"}
    assert schema_index({"FooBar": {"a": 1}, "Foo-Bar": {"a": 2}})["FooBar"] == {"a": 1}


def test_refs_placeholders_path_parameters_and_schemas() -> None:
    snapshot = {
        "components": {
            "schemas": {"Thing": {"type": "object"}},
            "parameters": {
                "Id": {"name": "id", "in": "path"},
                "Q": {"name": "q", "in": "query"},
            },
        }
    }
    assert resolve_ref({"$ref": "#/components/schemas/Thing"}, snapshot) == {"type": "object"}
    assert resolve_ref({"x": 1}, snapshot) == {"x": 1}
    assert resolve_ref({"$ref": "https://example/x"}, snapshot) == {"$ref": "https://example/x"}
    escaped = {"a/b": {"~key": 1}}
    assert resolve_ref({"$ref": "#/a~1b/~0key"}, escaped) == 1
    assert path_placeholders("/a/{id}/b/{other}") == ("id", "other")
    assert declared_path_parameters(
        {"parameters": [{"$ref": "#/components/parameters/Id"}, {"name": "x", "in": "query"}]},
        path_item={"parameters": [{"name": "path_id", "in": "path"}]},
        snapshot=snapshot,
    ) == {"id", "path_id"}
    assert declared_path_parameters({"parameters": [{"$ref": "#/x"}]}) == set()

    report = ContractReport()
    check_operation_path_parameters(
        report,
        operation_id="op",
        path="/x/{id}",
        operation_params=["id"],
        document={"parameters": [{"name": "id", "in": "path"}]},
    )
    assert report.ok
    bad = ContractReport()
    check_operation_path_parameters(
        bad,
        operation_id="op",
        path="/x/{id}",
        operation_params=["extra"],
        document={"parameters": []},
    )
    text = "\n".join(bad.failures)
    assert "contract path parameter 'id'" in text
    assert "path parameter 'id' is not declared" in text
    assert "operation path parameter 'extra'" in text


def test_security_and_request_response_schema_helpers() -> None:
    assert bearer_reachable([{"bearerAuth": []}])
    assert not bearer_reachable([{"cookie": []}])
    assert not bearer_reachable(None)
    assert not bearer_reachable({})
    operation = {
        "requestBody": {"content": {"application/json": {"schema": {"type": "object"}}}},
        "responses": {
            "404": {"content": {"application/json": {"schema": {"type": "string"}}}},
            "200": {"content": {"application/json": {"schema": {"type": "array"}}}},
        },
    }
    assert request_schema(operation) == {"type": "object"}
    assert request_schema(operation, "text/plain") is None
    assert request_schema({}) is None
    assert request_schema({"requestBody": "bad"}) is None
    assert success_schema(operation) == {"type": "array"}
    assert success_schema({"responses": {"200": None, "201": {"content": {}}}}) is None
    assert success_schema({}) is None


def test_model_introspection_and_check_generated_model() -> None:
    class FakeFieldInfo:
        def __init__(self, required: bool) -> None:
            self._required = required

        def is_required(self) -> bool:
            return self._required

    class FakeModel:
        model_fields = {"a": FakeFieldInfo(True), "b": FakeFieldInfo(False)}

    class FallbackField:
        default = ...

    class FallbackModel:
        model_fields = {"x": FallbackField(), "y": SimpleNamespace(default=1)}

    assert model_required_fields(FakeModel) == frozenset({"a"})
    assert model_required_fields(FallbackModel) == frozenset({"x"})
    assert model_required_fields(object()) == frozenset()

    class Model:
        model_fields = {"a": FakeFieldInfo(True)}

    class RootModelLike:
        model_fields = {"root": SimpleNamespace(annotation=list[Model])}

    assert is_root_model(RootModelLike)
    assert not is_root_model(Model)
    assert not is_root_model(object())

    generated = SimpleNamespace(Model=Model, RootModelLike=RootModelLike)
    report = ContractReport()

    check_generated_model(
        report,
        operation_id="op",
        role="request",
        model=None,
        schema=None,
        schema_index_map={},
        generated_module=generated,
    )
    assert report.ok

    check_generated_model(
        report,
        operation_id="op",
        role="request",
        model=Model,
        schema={"$ref": "#/components/schemas/Model", "required": ["a"]},
        schema_index_map={"Model": {"required": ["a"]}},
        generated_module=generated,
    )
    assert report.ok

    check_generated_model(
        report,
        operation_id="op",
        role="request",
        model=list[Model],
        schema={"$ref": "#/components/schemas/Model", "required": []},
        schema_index_map={"Model": {"required": []}},
        generated_module=generated,
        allow_list_model=True,
    )
    assert any("requires ['a']" in failure for failure in report.failures)

    report2 = ContractReport()
    check_generated_model(
        report2,
        operation_id="op",
        role="response",
        model=Model,
        schema={"required": ["a"]},
        schema_index_map={},
        generated_module=object(),
    )
    assert any("not a generated wire model" in failure for failure in report2.failures)

    report3 = ContractReport()
    check_generated_model(
        report3,
        operation_id="op",
        role="response",
        model=Model,
        schema={"$ref": "#/components/schemas/Missing"},
        schema_index_map={},
        generated_module=generated,
    )
    assert any("has no schema" in failure for failure in report3.failures)

    report4 = ContractReport()
    check_generated_model(
        report4,
        operation_id="op",
        role="response",
        model=object(),
        schema={},
        schema_index_map={},
        generated_module=generated,
    )
    assert any("has no class name" in failure for failure in report4.failures)

    root_report = ContractReport()
    check_generated_model(
        root_report,
        operation_id="op",
        role="response",
        model=RootModelLike,
        schema={"type": "array", "items": {"$ref": "#/components/schemas/Model"}},
        schema_index_map={},
        generated_module=generated,
    )
    assert root_report.ok
    wrong_root = ContractReport()
    check_generated_model(
        wrong_root,
        operation_id="op",
        role="response",
        model=RootModelLike,
        schema={"type": "array", "items": {"$ref": "#/components/schemas/Other"}},
        schema_index_map={},
        generated_module=generated,
    )
    assert any("schema array items are Other" in failure for failure in wrong_root.failures)
    string_root = ContractReport()
    check_generated_model(
        string_root,
        operation_id="op",
        role="response",
        model=RootModelLike,
        schema={"type": "array", "items": {"type": "string"}},
        schema_index_map={},
        generated_module=generated,
    )
    assert any("is not a list[str]" in failure for failure in string_root.failures)

    report5 = ContractReport()
    check_generated_model(
        report5,
        operation_id="op",
        role="request",
        model=Model,
        schema={"required": []},
        schema_index_map={},
        generated_module=generated,
        check_required=False,
    )
    assert report5.ok


def _write_wheel(
    directory: Path,
    *,
    name: str | None = None,
    entries: dict[str, str] | None = None,
    metadata: str | None = None,
) -> Path:
    wheel_name = name or f"{PACKAGE}-{VERSION}-py3-none-any.whl"
    path = directory / wheel_name
    files: dict[str, str] = {
        f"{PACKAGE}/__init__.py": "",
        f"{PACKAGE}/py.typed": "",
        f"{PACKAGE}-{VERSION}.dist-info/METADATA": metadata
        or (
            "Metadata-Version: 2.1\n"
            f"Name: {DIST}\n"
            f"Version: {VERSION}\n"
            "Requires-Python: >=3.14\n"
            "Requires-Dist: httpx>=0.1\n"
            "Requires-Dist: pydantic>=2; python_version >= '3.14'\n"
        ),
    }
    if entries is not None:
        files.update(entries)
    with zipfile.ZipFile(path, "w") as archive:
        for entry_name, content in files.items():
            archive.writestr(entry_name, content)
    return path


def _spec(**overrides: Any) -> DistributionSpec:
    values = {
        "distribution": DIST,
        "version": VERSION,
        "package": PACKAGE,
        "required_wheel_entries": (f"{PACKAGE}/__init__.py", f"{PACKAGE}/py.typed"),
        "expected_python": ">=3.14",
        "required_dependencies": ("httpx", "pydantic"),
    }
    values.update(overrides)
    return DistributionSpec(**values)


def _write_sdist(
    directory: Path,
    *,
    name: str | None = None,
    entries: dict[str, str] | None = None,
    format: int = tarfile.PAX_FORMAT,
    extra_names: list[str] | None = None,
) -> Path:
    sdist_name = name or f"{PACKAGE}-{VERSION}.tar.gz"
    path = directory / sdist_name
    root = f"{PACKAGE}-{VERSION}"
    files: dict[str, str] = {
        "PKG-INFO": "Metadata-Version: 2.1\n",
        "pyproject.toml": "[project]\n",
        f"src/{PACKAGE}/py.typed": "",
    }
    if entries is not None:
        files = entries
    with tarfile.open(path, "w:gz", format=format) as archive:
        for relative, content in files.items():
            data = content.encode("utf-8")
            info = tarfile.TarInfo(f"{root}/{relative}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        for extra in extra_names or []:
            info = tarfile.TarInfo(extra)
            info.size = 0
            archive.addfile(info, io.BytesIO(b""))
    return path


def test_check_wheel_valid_and_violations(tmp_path: Path) -> None:
    spec = _spec()
    wheel = _write_wheel(tmp_path)
    assert check_wheel(wheel, spec) == []

    bad = _write_wheel(
        tmp_path,
        name=f"{PACKAGE}-{VERSION}-py3-none-any.whl",
        entries={
            "tests/test_x.py": "",
            "scripts/run.py": "",
            "pkg/__pycache__/x.pyc": "",
            ".env": "",
            "uv.lock": "",
            "pyproject.toml": "",
            ".coverage": "",
        },
        metadata=("Metadata-Version: 2.1\nName: wrong\nVersion: 9.9.9\nRequires-Python: >=3.10\n"),
    )
    problems = "\n".join(check_wheel(bad, _spec(required_dependencies=("httpx",))))
    assert "forbidden wheel entries" in problems
    assert "METADATA Name is 'wrong'" in problems
    assert "METADATA Version is '9.9.9'" in problems
    assert "Requires-Python is '>=3.10'" in problems
    assert "does not require httpx" in problems

    missing = _write_wheel(
        tmp_path,
        entries={"__pycache__/x.pyc": ""},
    )
    # Remove required entries by writing a wheel with only metadata and forbidden.
    only_meta = tmp_path / "only_meta.whl"
    with zipfile.ZipFile(only_meta, "w") as archive:
        archive.writestr(
            f"{PACKAGE}-{VERSION}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {DIST}\nVersion: {VERSION}\n",
        )
    problems = check_wheel(only_meta, spec)
    text = "\n".join(problems)
    assert "unexpected wheel name" in text
    assert "missing wheel entries" in text
    assert "Requires-Python" in text
    assert "does not require httpx" in text
    assert "forbidden wheel entries" in "\n".join(check_wheel(missing, spec))

    no_metadata = tmp_path / f"{PACKAGE}-{VERSION}-py3-none-any.whl"
    no_metadata.write_bytes(b"")
    # Replace with an empty zip lacking metadata.
    with zipfile.ZipFile(no_metadata, "w") as archive:
        archive.writestr(f"{PACKAGE}/__init__.py", "")
        archive.writestr(f"{PACKAGE}/py.typed", "")
    text = "\n".join(check_wheel(no_metadata, spec))
    assert "no .dist-info/METADATA" in text
    corrupt = tmp_path / "corrupt.whl"
    corrupt.write_text("not a zip", encoding="utf-8")
    assert "cannot read wheel" in "\n".join(check_wheel(corrupt, spec))


def test_check_sdist_valid_violations_and_headers(tmp_path: Path) -> None:
    spec = _spec(required_sdist_entries=("PKG-INFO", "pyproject.toml", f"src/{PACKAGE}/py.typed"))
    sdist = _write_sdist(tmp_path)
    assert check_sdist(sdist, spec) == []
    spec_pax = _spec(
        required_sdist_entries=("PKG-INFO", "pyproject.toml"),
        require_sdist_pax_headers=True,
    )
    assert check_sdist(sdist, spec_pax) == []

    bad = _write_sdist(
        tmp_path,
        name="wrong.tar.gz",
        entries={
            "PKG-INFO": "x",
            "src/__pycache__/x.pyc": "",
            ".env": "",
            "dist/x": "",
            ".coverage": "",
        },
        extra_names=["outside/file.txt"],
    )
    text = "\n".join(check_sdist(bad, _spec(require_sdist_pax_headers=True)))
    assert "unexpected sdist name" in text
    assert "entries outside its top-level directory" in text
    assert "forbidden sdist entries" in text
    assert "missing sdist entries" in text

    empty = tmp_path / f"{PACKAGE}-{VERSION}.tar.gz"
    with tarfile.open(empty, "w:gz"):
        pass
    assert "sdist is empty" in "\n".join(check_sdist(empty, spec))

    corrupt = tmp_path / "corrupt.tar.gz"
    corrupt.write_text("not a tar", encoding="utf-8")
    assert "cannot read sdist" in "\n".join(check_sdist(corrupt, spec))

    # Header inspection direct tests.
    def gz_header(header: bytes) -> Path:
        path = tmp_path / f"h-{abs(hash(header))}.tar.gz"
        path.write_bytes(gzip.compress(header))
        return path

    posix = bytearray(512)
    posix[257:265] = b"ustar\x0000"
    assert client._check_sdist_headers(gz_header(bytes(posix))) == []
    gnu = bytearray(512)
    gnu[257:265] = b"ustar  \x00"
    assert "GNU tar headers" in "\n".join(client._check_sdist_headers(gz_header(bytes(gnu))))
    pax = bytearray(512)
    pax[156:157] = b"x"
    assert client._check_sdist_headers(gz_header(bytes(pax))) == []
    other = bytearray(512)
    assert "does not use POSIX/pax" in "\n".join(
        client._check_sdist_headers(gz_header(bytes(other)))
    )
    assert "truncated" in "\n".join(client._check_sdist_headers(gz_header(b"short")))
    bad_gz = tmp_path / "bad-header.tar.gz"
    bad_gz.write_text("nope", encoding="utf-8")
    assert "not a readable gzip" in "\n".join(client._check_sdist_headers(bad_gz))


def test_check_distributions_and_pyproject_spec(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "quoin-devtools"\nversion = "0.1.0"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    spec = spec_from_pyproject(project)
    assert spec.distribution == DIST
    assert spec.package == PACKAGE
    assert spec.expected_python == ">=3.14"
    assert spec.wheel_entries() == (
        f"{PACKAGE}/__init__.py",
        f"{PACKAGE}/py.typed",
    )

    _write_wheel(dist)
    _write_sdist(dist)
    assert check_distributions(dist, spec) == []

    none = tmp_path / "none"
    none.mkdir()
    problems = "\n".join(check_distributions(none, spec))
    assert "expected exactly one wheel" in problems
    assert "expected exactly one sdist" in problems
    problems = "\n".join(check_distributions(none, _spec(check_sdist=False)))
    assert "expected exactly one wheel" in problems
    assert "sdist" not in problems

    spec_nopy = spec_from_pyproject(project, require_py_typed=False)
    assert spec_nopy.wheel_entries() == (f"{PACKAGE}/__init__.py",)
    no_py = DistributionSpec(
        distribution=DIST,
        version=VERSION,
        package=None,
        required_wheel_entries=(),
    )
    assert no_py.wheel_entries() == ()

    for bad_text, match in [
        ("[tool.x]\n", "no \\[project\\]"),
        ('[project]\nname = "x"\n', "name and version"),
        ('[project]\nversion = "1"\n', "name and version"),
    ]:
        bad_project = tmp_path / f"bad-{abs(hash(bad_text))}"
        bad_project.mkdir()
        (bad_project / "pyproject.toml").write_text(bad_text, encoding="utf-8")
        with pytest.raises(ValueError, match=match):
            spec_from_pyproject(bad_project)


def test_check_wheel_main_success_error_and_failures(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "quoin-devtools"\nversion = "0.1.0"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    dist = tmp_path / "dist"
    dist.mkdir()
    _write_wheel(dist)
    _write_sdist(dist)
    assert (
        check_wheel_main(
            [
                "--dist",
                str(dist),
                "--project-dir",
                str(project),
                "--require-entry",
                f"{PACKAGE}/__init__.py",
                "--require-sdist-entry",
                f"src/{PACKAGE}/py.typed",
                "--require-pax-headers",
            ]
        )
        == 0
    )
    assert "OK" in capsys.readouterr().out

    assert check_wheel_main(["--dist", str(dist), "--project-dir", str(project), "--no-sdist"]) == 0
    assert ".whl OK" in capsys.readouterr().out

    assert (
        check_wheel_main(
            [
                "--dist",
                str(dist),
                "--project-dir",
                str(project),
                "--allow-missing-py-typed",
                "--require-entry",
                "missing.txt",
            ]
        )
        == 1
    )
    assert "missing.txt" in capsys.readouterr().err

    missing_project = tmp_path / "missing-project"
    missing_project.mkdir()
    assert check_wheel_main(["--dist", str(dist), "--project-dir", str(missing_project)]) == 2
    assert "distribution check error" in capsys.readouterr().err

    bad_config = tmp_path / "bad-project"
    bad_config.mkdir()
    (bad_config / "pyproject.toml").write_text("[project\n", encoding="utf-8")
    assert check_wheel_main(["--dist", str(dist), "--project-dir", str(bad_config)]) == 2


def test_codegen_paths_resolve_against_config_root_from_another_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    other = tmp_path / "elsewhere"
    root.mkdir()
    other.mkdir()
    input_path = root / "contracts" / "openapi.json"
    input_path.parent.mkdir()
    input_path.write_text("{}", encoding="utf-8")
    config = CodegenConfig(
        root=root,
        input_path=Path("contracts/openapi.json"),
        output_path=Path("src/pkg/models/_generated.py"),
    )
    commands: list[list[str]] = []
    content = "class A: ...\n"

    def fake_run(argv: list[str], *, cwd: Path, check: bool = False) -> Any:
        commands.append(list(argv))
        if "--output" in argv:
            target = Path(argv[argv.index("--output") + 1])
            assert target.is_absolute()
            target.write_text(content, encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.chdir(other)
    real_render = client.render_generated
    real_current = client.is_generated_current

    def render_with_fake(config_arg: CodegenConfig, output_arg: Path, **_: Any) -> None:
        real_render(config_arg, output_arg, runner=fake_run)

    def current_with_fake(
        config_arg: CodegenConfig, output_arg: Path | None = None, **_: Any
    ) -> bool:
        return real_current(config_arg, output_arg, runner=fake_run)

    monkeypatch.setattr(client, "render_generated", render_with_fake)
    monkeypatch.setattr(client, "is_generated_current", current_with_fake)
    assert codegen_main(config, ["--output", "src/pkg/models/_generated.py"]) == 0
    expected = root / "src" / "pkg" / "models" / "_generated.py"
    assert expected.read_text(encoding="utf-8") == content
    assert not (other / "src" / "pkg" / "models" / "_generated.py").exists()
    assert codegen_main(config, ["--output", "src/pkg/models/_generated.py", "--check"]) == 0
    assert all(
        Path(argv[argv.index("--output") + 1]).is_absolute()
        for argv in commands
        if "--output" in argv
    )


def test_check_generated_model_unwraps_array_items_and_resolves_refs() -> None:
    class FakeFieldInfo:
        def __init__(self, required: bool) -> None:
            self._required = required

        def is_required(self) -> bool:
            return self._required

    class Item:
        model_fields = {"a": FakeFieldInfo(True), "b": FakeFieldInfo(False)}

    generated = SimpleNamespace(Item=Item)
    item_schema = {"type": "object", "required": ["a"], "properties": {}}
    schema_map = {"Item": item_schema}
    array_schema = {
        "type": "array",
        "items": {"$ref": "#/components/schemas/Item"},
    }
    report = ContractReport()
    check_generated_model(
        report,
        operation_id="list_items",
        role="response",
        model=list[Item],
        schema=array_schema,
        schema_index_map=schema_map,
        generated_module=generated,
        allow_list_model=True,
    )
    assert report.ok, report.failures

    ref_array_map = {
        "ItemList": array_schema,
        "Item": item_schema,
    }
    report = ContractReport()
    check_generated_model(
        report,
        operation_id="list_items",
        role="response",
        model=list[Item],
        schema={"$ref": "#/components/schemas/ItemList"},
        schema_index_map=ref_array_map,
        generated_module=generated,
        allow_list_model=True,
    )
    assert report.ok, report.failures

    bad_item_schema = {"type": "object", "required": [], "properties": {}}
    report = ContractReport()
    check_generated_model(
        report,
        operation_id="list_items",
        role="response",
        model=list[Item],
        schema={"type": "array", "items": {"$ref": "#/components/schemas/Item"}},
        schema_index_map={"Item": bad_item_schema},
        generated_module=generated,
        allow_list_model=True,
    )
    assert any("requires ['a']" in failure for failure in report.failures)

    for schema in (
        {"type": "array"},
        {"type": "array", "items": {"$ref": "#/components/schemas/Missing"}},
    ):
        report = ContractReport()
        check_generated_model(
            report,
            operation_id="list_items",
            role="response",
            model=list[Item],
            schema=schema,
            schema_index_map={"Item": item_schema},
            generated_module=generated,
            allow_list_model=True,
        )
        assert any("has no item schema" in failure for failure in report.failures)
