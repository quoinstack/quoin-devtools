"""OpenAPI shaping, rendering, validation and export helpers."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from quoin_devtools.openapi import (
    HTTP_METHODS,
    build_openapi,
    check_rendered,
    export_openapi,
    iter_operations,
    operations,
    prune_unreferenced_schemas,
    render_json,
    render_openapi,
    select_paths,
    validate_openapi,
    validate_operation_ids,
    validate_security,
    write_rendered,
)


def test_render_json_is_deterministic_with_trailing_newline() -> None:
    rendered = render_json({"b": 1, "a": "é"})
    assert rendered == '{\n  "a": "\\u00e9",\n  "b": 1\n}\n'
    assert render_openapi({"a": 1}, ensure_ascii=False, sort_keys=False) == '{\n  "a": 1\n}\n'
    assert render_json({"a": 1}, indent=4) == '{\n    "a": 1\n}\n'


def test_check_and_write_rendered(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "openapi.json"
    assert not check_rendered(path, "x\n")
    write_rendered(path, "a\r\nb\n")
    assert path.read_bytes() == b"a\nb\n"
    assert check_rendered(path, "a\r\nb\n")
    assert not check_rendered(path, "other\n")


def test_iter_operations_and_operations() -> None:
    schema: dict[str, Any] = {
        "paths": {
            "/b": {"get": {"operationId": "b"}, "parameters": []},
            "/a": {"post": {"operationId": "a"}, "get": {"operationId": "a_get"}},
        }
    }
    assert [(path, method) for path, method, _ in iter_operations(schema)] == [
        ("/a", "get"),
        ("/a", "post"),
        ("/b", "get"),
    ]
    assert operations({"/x": {"GET": {}, "post": {}, "parameters": []}, "/y": "not-a-dict"}) == {
        ("GET", "/x"),
        ("POST", "/x"),
    }
    with pytest.raises(ValueError, match="no paths"):
        list(iter_operations({"paths": []}))
    assert list(iter_operations({"paths": {"/x": None}})) == []


def test_select_paths_filters_allowlist_included_and_excluded() -> None:
    schema: dict[str, Any] = {
        "paths": {
            "/api/v1/a": {},
            "/api/v1/b": {},
            "/internal/c": {},
            "/web": {},
        }
    }
    select_paths(schema, included_prefix="/api/v1")
    assert list(schema["paths"]) == ["/api/v1/a", "/api/v1/b"]
    select_paths(schema, excluded_prefix=("/api/v1/b",))
    assert list(schema["paths"]) == ["/api/v1/a"]
    select_paths(schema, kept=["/nope"])
    assert schema["paths"] == {}
    select_paths(schema, kept=["/x"], excluded_prefix="/x")
    assert schema["paths"] == {}
    with pytest.raises(ValueError, match="no paths"):
        select_paths({})


def test_prune_unreferenced_schemas_follows_refs() -> None:
    schema: dict[str, Any] = {
        "paths": {
            "/a": {
                "get": {
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {"schema": {"$ref": "#/components/schemas/A"}}
                            }
                        }
                    }
                }
            }
        },
        "components": {
            "parameters": {"P": {"schema": {"$ref": "#/components/schemas/C"}}},
            "schemas": {
                "A": {"properties": {"b": {"$ref": "#/components/schemas/B"}}},
                "B": {"items": [{"$ref": "#/components/schemas/E"}], "type": "array"},
                "C": {"type": "string"},
                "D": {"type": "integer"},
                "E": {"$ref": "#/components/schemas/Unknown"},
                "F": {"type": "boolean"},
            },
        },
    }
    prune_unreferenced_schemas(schema)
    assert set(schema["components"]["schemas"]) == {"A", "B", "C", "E"}
    assert list(schema["components"]["schemas"]) == ["A", "B", "C", "E"]


def test_prune_handles_missing_components_and_empty_schemas() -> None:
    for schema in ({}, {"components": {}}, {"components": {"schemas": {}}}):
        prune_unreferenced_schemas(schema)
        assert "paths" not in schema
    schema: dict[str, Any] = {"paths": {}, "components": {"schemas": None}}
    prune_unreferenced_schemas(schema)
    assert schema["components"]["schemas"] is None


def _operation(operation_id: str | None = "op", **extra: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if operation_id is not None:
        result["operationId"] = operation_id
    result.update(extra)
    return result


def test_validate_operation_ids_presence_uniqueness_and_expected() -> None:
    schema = {
        "paths": {
            "/a": {"get": _operation("a"), "post": _operation(None)},
            "/b": {"get": _operation(" ")},
            "/c": {"get": _operation("a")},
        }
    }
    problems = validate_operation_ids(schema)
    assert any("POST /a: missing explicit operationId" in p for p in problems)
    assert any("GET /b: missing explicit operationId" in p for p in problems)
    assert any("duplicate operationId 'a'" in p for p in problems)

    good = {"/a": {"get": _operation("a"), "post": _operation("b")}}
    good_schema = {"paths": good}
    expected = {"GET /a": "a", "POST /a": "b"}
    assert validate_operation_ids(good_schema, expected=expected) == []
    mismatch = validate_operation_ids(
        good_schema, expected={"GET /a": "wrong", "POST /a": "b", "DELETE /x": "z"}
    )
    assert any("operationId is 'a', expected 'wrong'" in p for p in mismatch)
    assert any("DELETE /x: expected operation is missing" in p for p in mismatch)
    non_exhaustive = validate_operation_ids(
        good_schema, expected={"GET /a": "a"}, expected_exhaustive=False
    )
    assert non_exhaustive == []
    unexpected = validate_operation_ids(good_schema, expected={"GET /a": "a"})
    assert any("POST /a: unexpected operation" in p for p in unexpected)


def test_validate_security_variants() -> None:
    good = {
        "components": {
            "securitySchemes": {
                "bearerAuth": {"type": "http"},
                "cookie": {"type": "apiKey"},
            }
        },
        "paths": {
            "/a": {
                "get": {
                    "security": [
                        {"bearerAuth": []},
                        {"cookie": []},
                    ]
                }
            }
        },
    }
    assert validate_security(good, required_schemes=["bearerAuth"]) == []
    assert (
        validate_security(
            good,
            required_schemes=["bearerAuth"],
            allowed_schemes=["bearerAuth", "cookie"],
            require_operation_security=True,
        )
        == []
    )
    problems = validate_security(
        good,
        required_schemes=["missing"],
        allowed_schemes=["bearerAuth"],
    )
    assert any("missing required scheme 'missing'" in p for p in problems)
    assert any("security scheme 'cookie' is not allowed" in p for p in problems)
    assert any("does not accept required scheme 'missing'" in p for p in problems)

    bad: dict[str, Any] = {
        "components": {
            "securitySchemes": {
                "bearerAuth": "not-a-mapping",
                "bad": {},
            }
        },
        "paths": {
            "/a": {
                "get": {"security": "not-a-list"},
                "post": {"security": []},
                "put": {"security": ["not-a-mapping", {"undefined": []}]},
                "delete": {},
            },
            "/b": {"get": {"security": [{"bad": []}]}},
        },
    }
    problems = validate_security(
        bad,
        allowed_schemes=["bearerAuth"],
        require_operation_security=True,
    )
    joined = "\n".join(problems)
    assert "security scheme 'bearerAuth' is not an object" in joined
    assert "security scheme 'bad' is not allowed" in joined
    assert "GET /a: operation security is not a list" in joined
    assert "POST /a: operation security is empty" in joined
    assert "PUT /a: security requirement is not an object" in joined
    assert "PUT /a: references undefined security scheme 'undefined'" in joined
    assert "DELETE /a: missing operation security" in joined
    assert "GET /b: security scheme 'bad' is not allowed" in joined


def test_validate_security_without_components() -> None:
    assert validate_security({}) == []
    schema = {"paths": {"/a": {"get": {"security": [{}]}}}}
    assert validate_security(schema) == []
    schema_bad_types = {"components": {"securitySchemes": []}, "paths": {}}
    problems = validate_security(schema_bad_types)
    assert problems == ["components.securitySchemes is not an object"]


def test_validate_openapi_combines_checks() -> None:
    schema = {
        "components": {"securitySchemes": {}},
        "paths": {"/a": {"get": {"operationId": "a"}}},
    }
    problems = validate_openapi(
        schema,
        expected_operation_ids={"GET /a": "a"},
        required_schemes=["bearerAuth"],
        require_operation_security=True,
    )
    assert any("missing required scheme 'bearerAuth'" in p for p in problems)
    assert any("missing operation security" in p for p in problems)


class _FakeApp:
    def __init__(self) -> None:
        self.calls = 0

    def openapi(self) -> dict[str, Any]:
        self.calls += 1
        return {
            "openapi": "3.1.0",
            "paths": {"/a": {"get": {"operationId": "a"}}},
            "nested": {"x": 1},
        }


def test_build_openapi_callbacks_bootstrap_and_transform() -> None:
    events: list[str] = []

    @contextmanager
    def bootstrap() -> Iterator[None]:
        events.append("enter")
        yield
        events.append("exit")

    app = _FakeApp()

    def load() -> _FakeApp:
        events.append("load")
        return app

    def transform(document: dict[str, Any]) -> None:
        events.append("transform")
        document["paths"] = {}
        document["nested"]["x"] = 2

    document = build_openapi(load, bootstrap=bootstrap, transform=transform)
    assert events == ["enter", "load", "exit", "transform"]
    assert document["nested"]["x"] == 2
    # Deep copy: the app's next document is unaffected.
    assert build_openapi(load, bootstrap=lambda: None)["nested"]["x"] == 1


class _BadApp:
    def openapi(self) -> Any:
        return []


def test_build_openapi_rejects_non_mapping() -> None:
    with pytest.raises(ValueError, match="did not return a mapping"):
        build_openapi(lambda: _BadApp())
    with pytest.raises(ValueError, match="callable openapi"):
        build_openapi(lambda: None)  # type: ignore[arg-type,return-value]


def test_export_openapi_write_check_transform_and_providers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "contracts" / "openapi.json"
    document = {"b": 2, "a": 1}
    assert export_openapi(output, document=document, display="contracts/openapi.json") == 0
    assert output.read_text(encoding="utf-8") == '{\n  "a": 1,\n  "b": 2\n}\n'
    assert "wrote contracts/openapi.json" in capsys.readouterr().out
    assert export_openapi(output, document=document, check=True) == 0
    assert "is up to date" in capsys.readouterr().out
    assert export_openapi(output, document={"a": 2}, check=True) == 1
    captured = capsys.readouterr()
    assert "is stale" in captured.err
    assert export_openapi(output, document_provider=lambda: {"z": 0}) == 0
    assert json.loads(output.read_text(encoding="utf-8")) == {"z": 0}

    app = _FakeApp()
    assert export_openapi(output, lambda: app, transform=lambda d: d.update({"t": True})) == 0
    loaded = json.loads(output.read_text(encoding="utf-8"))
    assert loaded["t"] is True
    assert "wrote" in capsys.readouterr().out

    events: list[str] = []

    @contextmanager
    def bootstrap() -> Iterator[None]:
        events.append("enter")
        yield
        events.append("exit")

    assert (
        export_openapi(
            output,
            document_provider=lambda: {"p": events.copy()},
            bootstrap=bootstrap,
            sort_keys=False,
            ensure_ascii=False,
        )
        == 0
    )
    assert json.loads(output.read_text(encoding="utf-8")) == {"p": ["enter"]}

    assert export_openapi(output, document={"k": 1}, display="custom.json") == 0
    assert (
        export_openapi(
            output,
            document={"k": 1},
            check=True,
            display="custom.json",
        )
        == 0
    )
    capsys.readouterr()


def test_export_openapi_requires_exactly_one_source(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="exactly one"):
        export_openapi(tmp_path / "x.json")
    with pytest.raises(ValueError, match="exactly one"):
        export_openapi(
            tmp_path / "x.json",
            lambda: _FakeApp(),
            document={"a": 1},
        )


def test_export_openapi_no_transform_branches(
    tmp_path: Path,
) -> None:
    output = tmp_path / "x.json"
    assert export_openapi(output, document={"a": 1}, sort_keys=False) == 0
    assert output.read_text(encoding="utf-8") == '{\n  "a": 1\n}\n'
    assert export_openapi(output, lambda: _FakeApp(), ensure_ascii=False) == 0
    assert export_openapi(output, document_provider=lambda: {"é": 1}, ensure_ascii=False) == 0
    assert "é" in output.read_text(encoding="utf-8")
    assert len(HTTP_METHODS) == 8


def test_validate_security_inherits_top_level_security() -> None:
    inherited = {
        "components": {"securitySchemes": {"bearerAuth": {"type": "http"}}},
        "security": [{"bearerAuth": []}],
        "paths": {"/a": {"get": {"operationId": "a"}}},
    }
    assert (
        validate_security(
            inherited,
            required_schemes=["bearerAuth"],
            allowed_schemes=["bearerAuth"],
            require_operation_security=True,
        )
        == []
    )

    undefined = {
        "components": {"securitySchemes": {"bearerAuth": {"type": "http"}}},
        "security": [{"missing": []}],
        "paths": {"/a": {"get": {}}},
    }
    problems = validate_security(undefined, required_schemes=["bearerAuth"])
    assert any("GET /a: references undefined security scheme 'missing'" in p for p in problems)
    assert any(
        "GET /a: operation does not accept required scheme 'bearerAuth'" in p for p in problems
    )

    empty_global = {
        "components": {"securitySchemes": {"bearerAuth": {"type": "http"}}},
        "security": [],
        "paths": {"/a": {"get": {}}},
    }
    assert "GET /a: operation security is empty" in validate_security(
        empty_global, require_operation_security=True
    )

    override = {
        "components": {
            "securitySchemes": {
                "bearerAuth": {"type": "http"},
                "cookie": {"type": "apiKey"},
            }
        },
        "security": [{"bearerAuth": []}],
        "paths": {"/a": {"get": {"security": [{"cookie": []}]}}},
    }
    problems = validate_security(override, required_schemes=["bearerAuth"])
    assert any("does not accept required scheme 'bearerAuth'" in p for p in problems)

    missing = {"paths": {"/a": {"get": {}}}}
    assert validate_security(missing, require_operation_security=True) == [
        "GET /a: missing operation security"
    ]
    malformed = {"security": "not-a-list", "paths": {"/a": {"get": {}}}}
    assert validate_security(malformed) == ["GET /a: operation security is not a list"]
