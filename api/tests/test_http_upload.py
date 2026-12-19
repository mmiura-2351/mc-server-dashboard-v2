"""Tests for the upload routes' own multipart reader (issue #5056).

``http_upload`` reads an upload route's multipart form with python-multipart's
documented parser, into spools of its own, so a full temporary directory is
told from a malformed body. These tests pin

- on the real app, that every multipart upload route answers a spool on a full
  disk 507 ``insufficient_storage``;
- on a small app built as the real one is, that every answer the plan's table
  lists is what the reader gives, the ones FastAPI's own reading gave included;
- that every spool the reader opens is closed, whichever way the request ends.

The requests are raw ASGI calls, so a test sees how much body the app pulled
from ``receive`` and can end the body with a disconnect.
"""

from __future__ import annotations

import errno
import io
import json
import logging
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Annotated, Any, BinaryIO

import anyio
import pytest
from fastapi import Depends, FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.types import Message

from mc_server_dashboard_api import http_upload
from mc_server_dashboard_api.http_body_limit import (
    RequestBodyLimitMiddleware,
    RequestBodyLimitRoute,
    request_body_limit,
)
from mc_server_dashboard_api.http_problem import (
    install_problem_handlers,
    problem,
    unhandled_exception_middleware,
)
from mc_server_dashboard_api.http_upload import (
    FormFile,
    upload_form_openapi,
    uploaded_form,
)
from tests.test_http_body_limit import _EXPECTED_OVERRIDES

_MIB = 1024 * 1024


@dataclass
class _Sent:
    status: int = 0
    body: bytes = b""
    # Body bytes the app pulled out of ``receive``.
    consumed: int = 0

    def json(self) -> Any:
        return json.loads(self.body)


def _scope(path: str, headers: dict[str, str], query: str = "") -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [
            (name.lower().encode(), value.encode("latin-1"))
            for name, value in headers.items()
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }


def _body(chunks: list[bytes], *, disconnect: bool = False) -> list[Message]:
    """The ``receive`` messages of a body sent as ``chunks``.

    It ends as the client ends it, or with the client going away.
    """

    messages: list[Message] = [
        {"type": "http.request", "body": chunk, "more_body": True} for chunk in chunks
    ]
    if disconnect:
        messages.append({"type": "http.disconnect"})
    else:
        messages.append({"type": "http.request", "body": b"", "more_body": False})
    return messages


async def _send(
    app: Any,
    messages: list[Message],
    *,
    path: str = "/items/1",
    headers: dict[str, str] | None = None,
    query: str = "",
    stall: anyio.Event | None = None,
) -> _Sent:
    """Send ``messages`` as the request's body.

    Once they are all read, ``receive`` says the client went away, or, given
    ``stall``, sets it and waits for ever.
    """

    sent = _Sent()
    pending = list(messages)

    async def receive() -> Message:
        if not pending and stall is not None:
            stall.set()
            await anyio.sleep_forever()
        if not pending:
            return {"type": "http.disconnect"}
        message = pending.pop(0)
        sent.consumed += len(message.get("body", b""))
        return message

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            sent.status = message["status"]
        elif message["type"] == "http.response.body":
            sent.body += message.get("body", b"")

    await app(_scope(path, headers or {}, query), receive, send)
    return sent


def _form(*parts: bytes, boundary: bytes = b"b") -> bytes:
    """A multipart body of ``parts``, each its headers, a blank line and data."""

    body = b"".join(b"--" + boundary + b"\r\n" + part + b"\r\n" for part in parts)
    return body + b"--" + boundary + b"--\r\n"


def _text(name: str, value: bytes) -> bytes:
    return f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode() + value


def _file(
    data: bytes, *, name: str = "file", filename: str = "f.zip", headers: bytes = b""
) -> bytes:
    disposition = (
        f'Content-Disposition: form-data; name="{name}"; filename="{filename}"'
    )
    return disposition.encode() + b"\r\n" + headers + b"\r\n" + data


def _logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        f"{record.levelname} {record.getMessage()}"
        + (" (traceback)" if record.exc_info else "")
        for record in caplog.records
        if record.name.startswith("mc_server_dashboard_api")
        and (
            record.levelno >= logging.WARNING
            or record.getMessage().startswith("upload refused")
        )
    ]


# --- every upload route of the real app ----------------------------------------


def _spool_on_a_full_disk() -> BinaryIO:
    # A real buffered file whose every write fails with ENOSPC, so the reader's
    # own flush and close meet the full disk too.
    return open("/dev/full", "w+b")  # noqa: SIM115


async def test_a_spool_that_fills_the_disk_is_507_on_every_upload_route(
    shared_app: FastAPI,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Issue #5056: a full temporary directory while a part was spooled answered
    # 400 bad_request, and logged no errno. The routes come from the published
    # document, so an upload route parsed some other way fails here too, and
    # they are the routes the body-limit inventory lists as uploads.
    monkeypatch.setattr(http_upload, "open_spool", _spool_on_a_full_disk)
    body = _form(_file(b"PK" * 64), _text("name", b"srv"))
    answers: dict[tuple[str, str], tuple[int, str, list[str]]] = {}
    async with shared_app.router.lifespan_context(shared_app):
        caplog.set_level(logging.INFO, logger="mc_server_dashboard_api")
        for path, operations in shared_app.openapi()["paths"].items():
            for method, operation in operations.items():
                content = operation.get("requestBody", {}).get("content", {})
                if "multipart/form-data" not in content:
                    continue
                caplog.clear()
                sent = await _send(
                    shared_app,
                    _body([body]),
                    path=re.sub(
                        r"\{[^}]+\}", "00000000-0000-0000-0000-000000000001", path
                    ),
                    headers={"content-type": "multipart/form-data; boundary=b"},
                )
                answers[(method.upper(), path)] = (
                    sent.status,
                    sent.json()["reason"],
                    _logged(caplog),
                )

    uploads = {
        operation for operation, limit in _EXPECTED_OVERRIDES.items() if limit[2]
    }
    assert answers.keys() == uploads
    for (method, path), answer in answers.items():
        template = path.removeprefix("/api")
        assert answer == (
            507,
            "insufficient_storage",
            [
                f"WARNING upload {method} {template}: ENOSPC spooling a file part "
                f"into {tempfile.gettempdir()}",
                f"INFO upload refused: {method} {template} answered 507 "
                "insufficient_storage",
            ],
        ), (method, path)


# --- the answers, on a small app built as the real one is ----------------------

_LIMIT = 2 * _MIB


class _ItemForm(BaseModel):
    model_config = ConfigDict(title="Body_item")

    file: FormFile
    name: str = Field(min_length=1)
    flag: bool = False
    count: int | None = None
    note: str | None = None


async def _credentialled(request: Request) -> bool:
    return "authorization" in request.headers


async def _guard(request: Request) -> None:
    # The route's own check of its caller, as a dependency.
    if refuse := request.headers.get("x-refuse"):
        raise problem(int(refuse), "refused")


def _small_app() -> FastAPI:
    app = FastAPI()
    app.router.route_class = RequestBodyLimitRoute
    install_problem_handlers(app)
    app.add_middleware(RequestBodyLimitMiddleware, credentialled=_credentialled)
    app.middleware("http")(unhandled_exception_middleware)

    @app.post("/items/{item_id}", openapi_extra=upload_form_openapi(_ItemForm))
    @request_body_limit(_LIMIT, reason="too_large", upload=True)
    async def item(
        item_id: str,
        request: Request,
        _guard: Annotated[None, Depends(_guard)],
        q: int = 0,
    ) -> dict[str, Any]:
        form = uploaded_form(request, _ItemForm)
        if form.name == "refuse":
            raise problem(409, "conflict")
        if form.name == "hang":
            request.app.state.entered.set()
            await anyio.sleep_forever()
        return {
            "filename": form.file.filename,
            "content": form.file.file.read().decode("latin-1"),
            "name": form.name,
            "flag": form.flag,
            "count": form.count,
            "note": form.note,
        }

    return app


_MULTIPART = {"content-type": "multipart/form-data; boundary=b", "authorization": "x"}
_GOOD = (_file(b"PK-data"), _text("name", b"srv"))


def _echo(**changes: Any) -> dict[str, Any]:
    return {
        "filename": "f.zip",
        "content": "PK-data",
        "name": "srv",
        "flag": False,
        "count": None,
        "note": None,
        **changes,
    }


def _missing(*names: str) -> list[dict[str, Any]]:
    return [
        {"type": "missing", "loc": ["body", name], "msg": "Field required"}
        for name in names
    ]


class _FailingFile(io.BytesIO):
    """A spool whose every write and rewind fails with ``code``."""

    def __init__(self, code: int) -> None:
        super().__init__()
        self._code = code

    def write(self, data: Any) -> int:
        raise OSError(self._code, os.strerror(self._code))

    def seek(self, *args: Any) -> int:
        raise OSError(self._code, os.strerror(self._code))


@dataclass
class _Case:
    messages: list[Message]
    status: int
    reason: str | None = None
    errors: list[dict[str, Any]] | None = None
    echo: dict[str, Any] | None = None
    headers: dict[str, str] = field(default_factory=lambda: dict(_MULTIPART))
    query: str = ""
    path: str = "/items/1"
    spool: Callable[[], BinaryIO] | None = None
    # How much body the app read, where that is the point.
    consumed: int | None = None
    # The lines logged at WARNING and above, and the refusal's INFO line.
    logs: list[str] | None = None


def _sent(*parts: bytes, **kwargs: Any) -> list[Message]:
    return _body([_form(*parts, **kwargs)])


_WHOLE = len(_form(*_GOOD))
_INT_PARSING = "Input should be a valid integer, unable to parse string as an integer"
_STREAMED_PAST = _body(
    [b"--b\r\n" + _file(b"")] + [b"z" * 64 * 1024] * (_LIMIT // (64 * 1024) + 2)
)

_CASES: dict[str, _Case] = {
    "01-well-formed": _Case(
        _sent(
            *_GOOD, _text("flag", b"true"), _text("count", b"5"), _text("note", b"hi")
        ),
        200,
        echo=_echo(flag=True, count=5, note="hi"),
    ),
    # A charset that is a codec but no text encoding: read as latin-1, as
    # Starlette read it, where the reader's first version answered 500.
    "01-charset-not-a-text-encoding": _Case(
        _sent(*_GOOD),
        200,
        echo=_echo(),
        headers={
            **_MULTIPART,
            "content-type": _MULTIPART["content-type"] + "; charset=hex",
        },
    ),
    # A codec that refuses every decode: 400, as FastAPI's failed read was.
    "01-charset-undefined": _Case(
        _sent(*_GOOD),
        400,
        "bad_request",
        headers={
            **_MULTIPART,
            "content-type": _MULTIPART["content-type"] + "; charset=undefined",
        },
    ),
    "02-no-content-type": _Case(
        _sent(*_GOOD),
        422,
        "validation_error",
        _missing("file", "name"),
        headers={"authorization": "x"},
        consumed=0,
    ),
    "02-json": _Case(
        _body([b"{}"]),
        422,
        "validation_error",
        _missing("file", "name"),
        headers={"content-type": "application/json", "authorization": "x"},
        consumed=0,
    ),
    # Changed (issue #5056): FastAPI read the body and named only ``file``.
    "03-urlencoded": _Case(
        _body([b"name=abc&flag=true"]),
        422,
        "validation_error",
        _missing("file", "name"),
        headers={
            "content-type": "application/x-www-form-urlencoded",
            "authorization": "x",
        },
        consumed=0,
    ),
    "04-no-boundary": _Case(
        _sent(*_GOOD),
        400,
        "bad_request",
        headers={"content-type": "multipart/form-data", "authorization": "x"},
        consumed=0,
    ),
    "05-boundary-over-256-bytes": _Case(
        _sent(*_GOOD, boundary=b"x" * 257),
        400,
        "bad_request",
        headers={
            "content-type": "multipart/form-data; boundary=" + "x" * 257,
            "authorization": "x",
        },
        consumed=0,
    ),
    "06-not-multipart": _Case(
        _body([b"hello, this is not multipart"]), 400, "bad_request"
    ),
    "07-no-content-disposition": _Case(
        _sent(b"Content-Type: text/plain\r\n\r\nv", *_GOOD), 400, "bad_request"
    ),
    "07-no-name": _Case(
        _sent(b'Content-Disposition: form-data; filename="a"\r\n\r\nv', *_GOOD),
        400,
        "bad_request",
    ),
    "08-nine-headers": _Case(
        _sent(
            _file(b"x", headers=b"".join(b"X-H%d: v\r\n" % i for i in range(8))),
            _GOOD[1],
        ),
        400,
        "bad_request",
    ),
    "08-header-line-over-4224-bytes": _Case(
        _sent(_file(b"x", headers=b"X-Long: " + b"v" * 4217 + b"\r\n"), _GOOD[1]),
        400,
        "bad_request",
    ),
    "09-text-part-over-1-mib": _Case(
        _sent(*_GOOD, _text("note", b"n" * (_MIB + 1))), 400, "bad_request"
    ),
    "09-text-part-of-1-mib": _Case(
        _sent(*_GOOD, _text("note", b"n" * _MIB)), 200, echo=_echo(note="n" * _MIB)
    ),
    "10-1001-text-parts": _Case(
        _sent(_GOOD[0], *[_text("name", b"s")] * 1001), 400, "bad_request"
    ),
    "10-1001-file-parts": _Case(
        _sent(*[_file(b"x")] * 1001, _GOOD[1]), 400, "bad_request"
    ),
    "11-client-disconnects": _Case(
        _body([_form(*_GOOD)[:40]], disconnect=True),
        400,
        "bad_request",
        logs=["INFO upload refused: POST /items/{item_id} answered 400 bad_request"],
    ),
    "12-empty-body": _Case(
        _body([]), 422, "validation_error", _missing("file", "name")
    ),
    "12-cut-before-a-closing-boundary": _Case(
        _body([_form(_text("name", b"srv"), _file(b"abc" * 10))[:-20]]),
        422,
        "validation_error",
        _missing("file"),
    ),
    "13-declared-past-the-limit": _Case(
        _sent(*_GOOD),
        413,
        "too_large",
        headers={**_MULTIPART, "content-length": str(_LIMIT + 1)},
    ),
    "13-streamed-past-the-limit": _Case(_STREAMED_PAST, 413, "too_large"),
    "14-no-credential": _Case(
        _body([b"--b\r\n" + _file(b"")] + [b"z" * 64 * 1024] * 3),
        413,
        "credential_required_for_body",
        headers={"content-type": "multipart/form-data; boundary=b"},
    ),
    # Changed (issue #5056): 400 bad_request, with no errno logged.
    "15-enospc": _Case(
        _sent(*_GOOD),
        507,
        "insufficient_storage",
        spool=_spool_on_a_full_disk,
        logs=[
            "WARNING upload POST /items/{item_id}: ENOSPC spooling a file part into "
            + tempfile.gettempdir(),
            "INFO upload refused: POST /items/{item_id} answered 507 "
            "insufficient_storage",
        ],
    ),
    # Changed (issue #5056), as 15-enospc: a full quota is a full disk.
    "15-edquot": _Case(
        _sent(*_GOOD),
        507,
        "insufficient_storage",
        spool=partial(_FailingFile, errno.EDQUOT),
        logs=[
            "WARNING upload POST /items/{item_id}: EDQUOT spooling a file part into "
            + tempfile.gettempdir(),
            "INFO upload refused: POST /items/{item_id} answered 507 "
            "insufficient_storage",
        ],
    ),
    # Changed (issue #5056): 400 bad_request, with nothing logged.
    "16-eio": _Case(
        _sent(*_GOOD),
        500,
        "internal_error",
        spool=partial(_FailingFile, errno.EIO),
        logs=["ERROR unhandled exception serving POST /items/1 (traceback)"],
    ),
    "17-required-absent": _Case(
        _sent(_GOOD[0]), 422, "validation_error", _missing("name")
    ),
    "17-required-empty": _Case(
        _sent(_GOOD[0], _text("name", b"")), 422, "validation_error", _missing("name")
    ),
    "18-optional-empty": _Case(
        _sent(*_GOOD, _text("count", b""), _text("note", b""), _text("flag", b"")),
        200,
        echo=_echo(),
    ),
    "19-file-without-a-filename": _Case(
        _sent(_text("file", b"abc"), _GOOD[1]),
        422,
        "validation_error",
        [
            {
                "type": "value_error",
                "loc": ["body", "file"],
                "msg": "Value error, Expected UploadFile, received: <class 'str'>",
            }
        ],
    ),
    "20-text-field-as-a-file": _Case(
        _sent(_GOOD[0], _file(b"s", name="name")),
        422,
        "validation_error",
        [
            {
                "type": "string_type",
                "loc": ["body", "name"],
                "msg": "Input should be a valid string",
            }
        ],
    ),
    "21-bad-bool-and-int": _Case(
        _sent(*_GOOD, _text("flag", b"maybe"), _text("count", b"abc")),
        422,
        "validation_error",
        [
            {
                "type": "bool_parsing",
                "loc": ["body", "flag"],
                "msg": "Input should be a valid boolean, unable to interpret input",
            },
            {"type": "int_parsing", "loc": ["body", "count"], "msg": _INT_PARSING},
        ],
    ),
    # UTF-7 is a codec that decodes to a lone surrogate.
    "21-lone-surrogate": _Case(
        _sent(_GOOD[0], _text("name", b"+2AA-")),
        422,
        "validation_error",
        [
            {
                "type": "string_unicode",
                "loc": ["body", "name"],
                "msg": "Input should be a valid string, unable to parse raw data "
                "as a unicode string",
            }
        ],
        headers={
            **_MULTIPART,
            "content-type": _MULTIPART["content-type"] + "; charset=utf-7",
        },
    ),
    # Changed (issue #5056): one 422 listed both errors.
    "22-bad-query-and-bad-form": _Case(
        _sent(_GOOD[0], _text("name", b"")),
        422,
        "validation_error",
        [{"type": "int_parsing", "loc": ["query", "q"], "msg": _INT_PARSING}],
        query="q=abc",
    ),
    "23-duplicate-field-and-file": _Case(
        _sent(
            _file(b"first", filename="1.zip"),
            *_GOOD[1:],
            _text("name", b"second"),
            _file(b"second", filename="2.zip"),
        ),
        200,
        echo=_echo(filename="2.zip", content="second", name="second"),
    ),
    "24-empty-filename": _Case(
        _sent(_file(b"data", filename=""), _GOOD[1]),
        200,
        echo=_echo(filename="", content="data"),
    ),
    # A file input sent with nothing chosen.
    "24-empty-filename-and-no-bytes": _Case(
        _sent(_file(b"", filename=""), _GOOD[1]),
        422,
        "validation_error",
        _missing("file"),
    ),
    "25-content-transfer-encoding": _Case(
        _sent(
            _file(b"aGVsbG8=", headers=b"Content-Transfer-Encoding: base64\r\n"),
            _GOOD[1],
        ),
        200,
        echo=_echo(content="aGVsbG8="),
    ),
    "26-401-after-the-read": _Case(
        _sent(_GOOD[0]),
        401,
        "refused",
        headers={**_MULTIPART, "x-refuse": "401"},
        consumed=len(_form(_GOOD[0])),
    ),
    "26-403-after-the-read": _Case(
        _sent(_GOOD[0]),
        403,
        "refused",
        headers={**_MULTIPART, "x-refuse": "403"},
        consumed=len(_form(_GOOD[0])),
    ),
    "26-404-after-the-read": _Case(
        _sent(_GOOD[0]),
        404,
        "refused",
        headers={**_MULTIPART, "x-refuse": "404"},
        consumed=len(_form(_GOOD[0])),
    ),
    "27-nul-in-a-query-value": _Case(
        _sent(*_GOOD),
        422,
        "validation_error",
        [
            {
                "type": "string_contains_nul",
                "loc": ["query", "tag"],
                "msg": "String should not contain a NUL character",
            }
        ],
        query="tag=%00",
        consumed=0,
    ),
    "27-nul-in-a-path-value": _Case(
        _sent(*_GOOD),
        422,
        "validation_error",
        [
            {
                "type": "string_contains_nul",
                "loc": ["path", "item_id"],
                "msg": "String should not contain a NUL character",
            }
        ],
        path="/items/a\x00b",
        consumed=0,
    ),
    "28-semicolon-inside-quotes": _Case(
        _sent(_file(b"PK-data", filename="a;b.zip"), _GOOD[1]),
        200,
        echo=_echo(filename="a;b.zip"),
    ),
    "28-escaped-quote": _Case(
        _sent(_file(b"PK-data", filename='a\\"b.zip'), _GOOD[1]),
        200,
        echo=_echo(filename='a"b.zip'),
    ),
    "28-windows-path": _Case(
        _sent(_file(b"PK-data", filename="C:\\dir\\x.zip"), _GOOD[1]),
        200,
        echo=_echo(filename="x.zip"),
    ),
    "28-extended-filename-ignored": _Case(
        _sent(
            b"Content-Disposition: form-data; name=\"file\"; filename*=UTF-8''s.zip; "
            b'filename="p.zip"\r\n\r\nPK-data',
            _GOOD[1],
        ),
        200,
        echo=_echo(filename="p.zip"),
    ),
}


@pytest.mark.parametrize("case", _CASES.values(), ids=_CASES.keys())
async def test_every_row_of_the_answer_table_answers_as_it_says(
    case: _Case,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The rows of the plan's table (issue #5056). Every row FastAPI's own
    # reading answered keeps its answer; the four marked "Changed" are the
    # fix (15), the correction (16) and the two 422 lists the owner accepted
    # (3, 22).
    if case.spool is not None:
        monkeypatch.setattr(http_upload, "open_spool", case.spool)
    caplog.set_level(logging.INFO, logger="mc_server_dashboard_api")

    sent = await _send(
        _small_app(),
        case.messages,
        path=case.path,
        headers=case.headers,
        query=case.query,
    )

    assert sent.status == case.status, sent.body
    if case.echo is not None:
        assert sent.json() == case.echo
    else:
        assert sent.json()["reason"] == case.reason
        assert sent.json().get("errors") == case.errors
    if case.consumed is not None:
        assert sent.consumed == case.consumed
    if case.status == 413:
        assert sent.consumed <= _LIMIT + 64 * 1024
    if case.logs is not None:
        assert _logged(caplog) == case.logs


# --- every spool is closed -------------------------------------------------------


class _Spools:
    """A spool factory that keeps every spool it hands out."""

    def __init__(self, make: Callable[[], BinaryIO]) -> None:
        self.made: list[BinaryIO] = []
        self._make = make

    def __call__(self) -> BinaryIO:
        spool = self._make()
        self.made.append(spool)
        return spool


_REAL_SPOOL = http_upload.open_spool
_FILE_THEN = b"--b\r\n" + _file(b"x" * 100) + b"\r\n"


def _exits() -> dict[str, tuple[Callable[[], BinaryIO], list[Message], dict[str, str]]]:
    return {
        "413-from-the-middleware": (
            _REAL_SPOOL,
            _STREAMED_PAST,
            _MULTIPART,
        ),
        "400-malformed": (
            _REAL_SPOOL,
            _body([_FILE_THEN + b"--b\r\nContent-Type: x\r\n\r\nv\r\n--b--\r\n"]),
            _MULTIPART,
        ),
        "507-full-disk": (_spool_on_a_full_disk, _sent(*_GOOD), _MULTIPART),
        "500-other-errno": (
            partial(_FailingFile, errno.EIO),
            _sent(*_GOOD),
            _MULTIPART,
        ),
        "400-client-disconnects": (
            _REAL_SPOOL,
            _body([_FILE_THEN], disconnect=True),
            _MULTIPART,
        ),
        # The body stops coming after a file part has begun.
        "cancelled-while-reading": (
            _REAL_SPOOL,
            [{"type": "http.request", "body": _FILE_THEN, "more_body": True}],
            _MULTIPART,
        ),
        "403-dependency": (
            _REAL_SPOOL,
            _sent(*_GOOD),
            {**_MULTIPART, "x-refuse": "403"},
        ),
        "422-validation": (_REAL_SPOOL, _sent(_GOOD[0]), _MULTIPART),
        "409-endpoint": (
            _REAL_SPOOL,
            _sent(_GOOD[0], _text("name", b"refuse")),
            _MULTIPART,
        ),
        "cancelled-in-the-endpoint": (
            _REAL_SPOOL,
            _sent(_GOOD[0], _text("name", b"hang")),
            _MULTIPART,
        ),
        "200-success": (_REAL_SPOOL, _sent(*_GOOD), _MULTIPART),
    }


@pytest.mark.parametrize("exit_", _exits().keys())
async def test_every_spool_is_closed_whichever_way_the_request_ends(
    exit_: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    make, messages, headers = _exits()[exit_]
    spools = _Spools(make)
    monkeypatch.setattr(http_upload, "open_spool", spools)
    app = _small_app()
    # Set when the request ends, or when it waits for a body that never comes
    # or in the endpoint; the request is then cancelled.
    app.state.entered = anyio.Event()

    async def request() -> None:
        await _send(app, messages, headers=headers, stall=app.state.entered)
        app.state.entered.set()

    async with anyio.create_task_group() as group:
        group.start_soon(request)
        await app.state.entered.wait()
        group.cancel_scope.cancel()

    assert spools.made
    assert [spool.closed for spool in spools.made] == [True] * len(spools.made)
