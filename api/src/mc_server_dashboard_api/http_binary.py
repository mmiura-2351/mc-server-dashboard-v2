"""The OpenAPI declaration of a response whose body is raw bytes (issue #4757).

A download route returns its own streaming response, so FastAPI does not learn
the media type from it. It documents the route's default class instead,
``JSONResponse``, as ``application/json``. A route that streams bytes therefore
names ``response_class=StreamingResponse``, whose media type is unset so nothing
is declared by default, and gives its 200 :func:`binary_openapi_response`.
"""

from __future__ import annotations

from typing import Any


def binary_openapi_response(*media_types: str) -> dict[str, Any]:
    """An OpenAPI response whose body is a string of one of ``media_types``.

    For a route's ``responses=``. The schema is OpenAPI 3.1's spelling of raw
    bytes, the one FastAPI gives an uploaded file.
    """

    return {
        "content": {
            media_type: {"schema": {"type": "string", "contentMediaType": media_type}}
            for media_type in media_types
        }
    }
