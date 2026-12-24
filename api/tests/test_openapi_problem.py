"""The OpenAPI document declares the one problem+json error body.

The errors the API answers are the body ``http_problem`` renders, whatever their
status, except where a route declares another body, so the document registers it once
as ``Problem`` and gives every operation a ``default`` response of it. The 422 FastAPI
declares on its own is that body too, and the routers that require a credential declare
their 401.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from fastapi import FastAPI

_PROBLEM_CONTENT = {
    "application/problem+json": {"schema": {"$ref": "#/components/schemas/Problem"}}
}
_METHODS = {"get", "put", "post", "delete", "patch", "head"}


def _operations(schema: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    for path, item in schema["paths"].items():
        for method, operation in item.items():
            if method in _METHODS:
                yield f"{method.upper()} {path}", operation


def test_every_operation_defaults_to_the_problem_schema(shared_app: FastAPI) -> None:
    schema = shared_app.openapi()

    problem = schema["components"]["schemas"]["Problem"]
    assert set(problem["required"]) == {"type", "title", "status", "reason"}
    assert set(problem["properties"]) == {"type", "title", "status", "reason"}
    assert problem["additionalProperties"] is True
    missing = [
        name
        for name, operation in _operations(schema)
        if operation["responses"].get("default", {}).get("content") != _PROBLEM_CONTENT
    ]
    assert missing == []
    # A status a route answers with another body is declared on the route, so
    # ``default`` does not cover it: readyz's 503 is the readiness report.
    readyz = schema["paths"]["/api/readyz"]["get"]["responses"]["503"]
    assert readyz["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ReadinessResponse"
    }


def test_validation_errors_are_declared_as_problems(shared_app: FastAPI) -> None:
    schema = shared_app.openapi()

    declared = {
        name: operation["responses"]["422"]["content"]
        for name, operation in _operations(schema)
        if "422" in operation["responses"]
    }
    assert "POST /api/auth/login" in declared
    assert {
        name for name, content in declared.items() if content != _PROBLEM_CONTENT
    } == set()
    assert "HTTPValidationError" not in schema["components"]["schemas"]
    assert "ValidationError" not in schema["components"]["schemas"]


def test_authenticated_operations_declare_401(shared_app: FastAPI) -> None:
    schema = shared_app.openapi()

    # A bearer route carries ``security``; the data plane takes the Worker
    # credential, which is not an OpenAPI security scheme.
    authenticated = [
        (name, operation)
        for name, operation in _operations(schema)
        if "security" in operation or " /api/data-plane/" in name
    ]
    assert len(authenticated) > 100
    missing = [
        name
        for name, operation in authenticated
        if operation["responses"].get("401", {}).get("content") != _PROBLEM_CONTENT
    ]
    assert missing == []
    login = schema["paths"]["/api/auth/login"]["post"]["responses"]["401"]
    assert login["content"] == _PROBLEM_CONTENT
    assert "Retry-After" in login["headers"]
