"""The OpenAPI document declares what a binary download answers (issue #4757).

These routes stream bytes, not JSON, so each one's 200 names the media type it
sends, as a string of that media type, and no ``application/json``. The HEAD
probe answers with the GET's headers, so it declares the same.
"""

from __future__ import annotations

from fastapi import FastAPI

_SERVER = "/api/communities/{community_id}/servers/{server_id}"
_DOWNLOADS = {
    f"{_SERVER}/backups/{{backup_id}}/download": ["application/gzip"],
    f"{_SERVER}/export": ["application/zip"],
    # A directory streams as a zip, a file as its own bytes.
    f"{_SERVER}/files/download": ["application/zip", "application/octet-stream"],
    f"{_SERVER}/client-mods/download": ["application/zip"],
    f"{_SERVER}/client-mods/mrpack": ["application/x-modrinth-modpack+zip"],
    "/api/resource-packs/{resource_pack_id}/download": ["application/zip"],
    "/api/public/resource-packs/{resource_pack_id}/{filename}": ["application/zip"],
}
_WORKING_SET = (
    "/api/data-plane/communities/{community_id}/servers/{server_id}/working-set"
)


def _binary(*media_types: str) -> dict[str, object]:
    return {
        media_type: {"schema": {"type": "string", "contentMediaType": media_type}}
        for media_type in media_types
    }


def test_binary_downloads_declare_their_media_type(shared_app: FastAPI) -> None:
    paths = shared_app.openapi()["paths"]

    expected = {
        (method, path): _binary(*media_types)
        for path, media_types in _DOWNLOADS.items()
        for method in ("get", "head")
    }
    expected["get", _WORKING_SET] = _binary("application/x-tar")
    wrong = {
        f"{method.upper()} {path}": paths[path][method]["responses"]["200"].get(
            "content"
        )
        for (method, path), content in expected.items()
        if paths[path][method]["responses"]["200"].get("content") != content
    }
    assert wrong == {}
