"""An upload route's multipart form, read by the API itself (issue #5056).

The six upload routes take a multipart form: a file part and a few short text
parts. FastAPI would read it through Starlette's form parser, into temporary
files Starlette opens, and answer any failure of that read 400 ``bad_request``,
so a full temporary directory could not be told from a malformed body. An
upload route's form is read here instead, with python-multipart's documented
streaming parser (``MultipartParser``, its callbacks, ``write`` and
``finalize``), into temporary files of the API's own, and the read answers for
itself:

* a temporary directory that fills while a file part is spooled (``ENOSPC``, or
  ``EDQUOT`` for a quota) is 507 ``insufficient_storage``, with one WARNING
  naming the errno and the directory;
* any other failure of a spool is the ``OSError`` it is, so the catch-all
  answers 500 and logs its traceback;
* a body that is not a multipart form, one without a boundary or with one over
  256 bytes, a part without a ``Content-Disposition`` ``name``, more than 8
  headers on a part or a header line over 4224 bytes, a text part over 1 MiB,
  more than 1000 text parts or 1000 file parts, a ``charset`` that refuses every
  decode (``undefined``), and a client that goes away mid-body are 400
  ``bad_request``, the limits and the answer Starlette and FastAPI gave.

A body of another content type is left unread, and the form is empty. Names,
file names and text parts are decoded with the form's ``charset`` (UTF-8 by
default), and as latin-1 where it is unknown, is no text encoding or cannot
decode them, as Starlette decoded them.

**Who reads it.** The route class every router is built with
(:class:`~mc_server_dashboard_api.http_body_limit.RequestBodyLimitRoute`) wraps
the FastAPI handler of a route declared with ``upload=True`` in
:func:`reading_upload_form`. The form is read before FastAPI's handler, so
before the route's dependencies, as FastAPI read it, and through the ASGI
``receive`` channel the body-limit middleware wraps, so its limits apply as
before. The form is left on ``request.state``. The endpoint validates it against
its form model with :func:`uploaded_form`, after its dependencies, and declares
the model in its OpenAPI document with :func:`upload_form_openapi`.

**The spools.** A file part goes into a ``tempfile.SpooledTemporaryFile`` that
holds up to 1 MiB in memory, then moves to the API's temporary directory, as
Starlette's did. The parser's callbacks only record what they were given; the
writes, and the flush and rewind at a part's end, run on a worker thread once
per received chunk, so the event loop never waits on the disk and a full disk
shows in the read. Every spool is closed when the request ends, on a thread and
shielded from cancellation; a close that fails while another error is on its
way out does not replace it.
"""

from __future__ import annotations

import codecs
import errno
import logging
import tempfile
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from functools import partial
from typing import Annotated, Any, BinaryIO, TypeVar, cast

import anyio
from fastapi import FastAPI, status
from pydantic import BaseModel, PlainValidator, ValidationError, WithJsonSchema
from python_multipart import MultipartParser
from python_multipart.exceptions import FormParserError
from starlette.requests import Request
from starlette.responses import Response

from mc_server_dashboard_api.http_problem import (
    INSUFFICIENT_STORAGE_REASON,
    ProblemException,
    problem,
    validation_problem,
)
from mc_server_dashboard_api.shielded_cleanup import shielded_cleanup

_logger = logging.getLogger(__name__)

# Starlette's limits, which the upload routes had through FastAPI: what a file
# part holds in memory before it moves to disk, the largest text part, and the
# most text parts and file parts in one form.
_SPOOL_MEMORY_BYTES = 1024 * 1024
_MAX_TEXT_PART_BYTES = 1024 * 1024
_MAX_TEXT_PARTS = 1000
_MAX_FILE_PARTS = 1000

# The errnos of a full disk and of a full quota.
_FULL_DISK_ERRNOS = frozenset({errno.ENOSPC, errno.EDQUOT})

# The ``request.state`` attribute the form travels on to the endpoint.
_STATE_ATTRIBUTE = "upload_form"

_Handler = Callable[[Request], Coroutine[Any, Any, Response]]
_Model = TypeVar("_Model", bound=BaseModel)


@dataclass(frozen=True)
class UploadedFile:
    """A file part: its ``filename``, and its bytes, rewound, in ``file``."""

    filename: str
    file: BinaryIO
    size: int


def _uploaded_file(value: object) -> UploadedFile:
    if not isinstance(value, UploadedFile):
        # FastAPI's words for a text part where a file belongs, kept so the
        # 422 reads as it did.
        raise ValueError(f"Expected UploadFile, received: {type(value)}")
    return value


# A form model's file field: a file part, declared as OpenAPI declares a file.
FormFile = Annotated[
    UploadedFile,
    PlainValidator(_uploaded_file),
    WithJsonSchema(
        {
            "type": "string",
            "format": "binary",
            "contentMediaType": "application/octet-stream",
        }
    ),
]


def open_spool() -> BinaryIO:
    """A new spool for a file part (module docstring)."""

    return cast(BinaryIO, tempfile.SpooledTemporaryFile(max_size=_SPOOL_MEMORY_BYTES))


def _bad_request() -> ProblemException:
    return problem(status.HTTP_400_BAD_REQUEST, "bad_request")


def _split(value: str) -> list[str]:
    """``value`` cut at each ``;`` outside a quoted string.

    A ``"`` opens or closes a quoted string unless a backslash comes right
    before it, as python-multipart and the standard library's ``email`` package
    read one.
    """

    items: list[str] = []
    start = 0
    quoted = False
    for index, char in enumerate(value):
        if char == '"' and value[index - 1 : index] != "\\":
            quoted = not quoted
        elif char == ";" and not quoted:
            items.append(value[start:index])
            start = index + 1
    items.append(value[start:])
    return items


def _options(value: str) -> tuple[str, dict[str, str]]:
    """A header value's first item, lowercased, and its parameters.

    ``form-data; name="file"; filename="a.zip"`` is ``("form-data", {"name":
    "file", "filename": "a.zip"})``. The name of a parameter with a ``=`` is
    lowercased, and the last parameter of a name counts. A quoted value loses
    its quotes, with ``\\\\`` and ``\\"`` unescaped. A name with a ``*`` in it
    is the extended syntax RFC 7578 Section 4.2 forbids in a form, and is left
    out. A ``filename`` that is a Windows path, as old browsers sent one, is
    its last segment.
    """

    first, *parameters = _split(value)
    options: dict[str, str] = {}
    for parameter in parameters:
        name, equals, text = parameter.partition("=")
        name = name.strip(" \t")
        if equals:
            name = name.lower()
        text = text.strip(" \t")
        if "*" in name:
            continue
        if len(text) >= 2 and text[0] == text[-1] == '"':
            text = text[1:-1].replace("\\\\", "\\").replace('\\"', '"')
        if name == "filename" and (text[1:3] == ":\\" or text[:2] == "\\\\"):
            text = text.rpartition("\\")[2]
        options[name] = text
    return first.strip(" \t").lower(), options


def _charset(name: str) -> str:
    """The codec the form's names and text parts are decoded with."""

    try:
        return codecs.lookup(name).name
    except LookupError:
        return "latin-1"


# What the parser's callbacks record (module docstring).
_PART_BEGIN, _HEADER_NAME, _HEADER_VALUE, _HEADER_END = range(4)
_HEADERS_FINISHED, _PART_DATA, _PART_END = range(4, 7)


class _Reader:
    """The form read so far, and the spool writes still to run."""

    def __init__(self, charset: str) -> None:
        self.events: list[tuple[int, bytes]] = []
        self.items: list[tuple[str, str | UploadedFile]] = []
        # Every spool opened, that of a part that never ended included.
        self.spools: list[BinaryIO] = []
        self._charset = charset
        self._writes: list[Callable[[], object]] = []
        self._texts = 0
        self._files = 0
        self._header_name = bytearray()
        self._header_value = bytearray()
        self._disposition = b""
        self._name = ""
        self._filename = ""
        self._text = bytearray()
        self._spool: BinaryIO | None = None
        self._size = 0

    def parser(self, boundary: str) -> MultipartParser:
        events = self.events

        def notice(kind: int) -> Callable[[], None]:
            return lambda: events.append((kind, b""))

        def data(kind: int) -> Callable[[bytes, int, int], None]:
            return lambda chunk, start, end: events.append((kind, chunk[start:end]))

        try:
            return MultipartParser(
                boundary.encode("latin-1"),
                {
                    "on_part_begin": notice(_PART_BEGIN),
                    "on_header_field": data(_HEADER_NAME),
                    "on_header_value": data(_HEADER_VALUE),
                    "on_header_end": notice(_HEADER_END),
                    "on_headers_finished": notice(_HEADERS_FINISHED),
                    "on_part_data": data(_PART_DATA),
                    "on_part_end": notice(_PART_END),
                },
            )
        except FormParserError as exc:
            raise _bad_request() from exc

    def _decode(self, raw: bytes | bytearray) -> str:
        try:
            return raw.decode(self._charset)
        except (UnicodeDecodeError, LookupError):
            # As Starlette decoded a form: bytes the charset cannot decode,
            # and a charset that is no text encoding (``hex``, ``base64``), are
            # read as latin-1.
            return raw.decode("latin-1")
        except UnicodeError as exc:
            # The ``undefined`` codec refuses every decode. FastAPI answered
            # that read 400.
            raise _bad_request() from exc

    async def take(self, method: str, path: str) -> None:
        """Walk the events recorded so far, then run the spool writes they made."""

        for kind, chunk in self.events:
            self._walk(kind, chunk)
        self.events.clear()
        if not self._writes:
            return
        writes = list(self._writes)
        self._writes.clear()
        try:
            await anyio.to_thread.run_sync(_run, writes)
        except OSError as exc:
            if exc.errno not in _FULL_DISK_ERRNOS:
                raise
            _logger.warning(
                "upload %s %s: %s spooling a file part into %s",
                method,
                path,
                errno.errorcode[exc.errno],
                tempfile.gettempdir(),
            )
            raise problem(
                status.HTTP_507_INSUFFICIENT_STORAGE, INSUFFICIENT_STORAGE_REASON
            ) from exc

    def _walk(self, kind: int, chunk: bytes) -> None:
        if kind == _PART_BEGIN:
            self._disposition = b""
        elif kind == _HEADER_NAME:
            self._header_name += chunk
        elif kind == _HEADER_VALUE:
            self._header_value += chunk
        elif kind == _HEADER_END:
            if self._header_name.lower() == b"content-disposition":
                self._disposition = bytes(self._header_value)
            self._header_name.clear()
            self._header_value.clear()
        elif kind == _HEADERS_FINISHED:
            self._begin_part()
        elif kind == _PART_DATA:
            if self._spool is None:
                if len(self._text) + len(chunk) > _MAX_TEXT_PART_BYTES:
                    raise _bad_request()
                self._text += chunk
            else:
                self._size += len(chunk)
                self._writes.append(partial(self._spool.write, chunk))
        elif kind == _PART_END:
            if self._spool is None:
                self.items.append((self._name, self._decode(self._text)))
            else:
                self._writes.append(partial(_rewind, self._spool))
                self.items.append(
                    (self._name, UploadedFile(self._filename, self._spool, self._size))
                )

    def _begin_part(self) -> None:
        _, options = _options(self._disposition.decode("latin-1"))
        if "name" not in options:
            raise _bad_request()
        self._name = self._decode(options["name"].encode("latin-1"))
        if "filename" in options:
            self._files += 1
            if self._files > _MAX_FILE_PARTS:
                raise _bad_request()
            self._filename = self._decode(options["filename"].encode("latin-1"))
            self._spool = open_spool()
            self.spools.append(self._spool)
            self._size = 0
        else:
            self._texts += 1
            if self._texts > _MAX_TEXT_PARTS:
                raise _bad_request()
            self._spool = None
            self._text = bytearray()


def _run(writes: list[Callable[[], object]]) -> None:
    for write in writes:
        write()


def _rewind(spool: BinaryIO) -> None:
    # The flush makes a full disk show here, in the read.
    spool.flush()
    spool.seek(0)


async def _read(request: Request, path: str) -> _Reader:
    """Read ``request``'s multipart form (module docstring)."""

    content_type, parameters = _options(request.headers.get("content-type", ""))
    reader = _Reader(_charset(parameters.get("charset", "utf-8")))
    if content_type != "multipart/form-data":
        return reader
    if "boundary" not in parameters:
        raise _bad_request()
    parser = reader.parser(parameters["boundary"])
    try:
        while True:
            message = await request.receive()
            if message["type"] == "http.disconnect":
                raise _bad_request()
            body = message.get("body", b"")
            if body:
                try:
                    parser.write(body)
                except FormParserError as exc:
                    raise _bad_request() from exc
                await reader.take(request.method, path)
            if not message.get("more_body", False):
                break
        try:
            parser.finalize()
        except FormParserError as exc:
            raise _bad_request() from exc
        await reader.take(request.method, path)
    except BaseException:
        await _close(reader.spools, error_in_flight=True)
        raise
    return reader


def _close_all(spools: list[BinaryIO], error_in_flight: bool) -> None:
    failure: OSError | None = None
    for spool in spools:
        try:
            spool.close()
        except OSError as exc:
            # A close flushes what is still buffered, and on a full disk fails
            # as the write did. The file is closed all the same.
            failure = failure or exc
    if failure is not None and not error_in_flight:
        raise failure


async def _close(spools: list[BinaryIO], *, error_in_flight: bool) -> None:
    if spools:
        with shielded_cleanup("closing an upload's spools"):
            await anyio.to_thread.run_sync(_close_all, spools, error_in_flight)


def reading_upload_form(handler: _Handler, *, path: str) -> _Handler:
    """Wrap an upload route's FastAPI handler so its form is read here first.

    ``path`` is the route's path template, for the WARNING of a full disk.
    """

    async def handle(request: Request) -> Response:
        reader = await _read(request, path)
        setattr(request.state, _STATE_ATTRIBUTE, reader.items)
        try:
            response = await handler(request)
        except BaseException:
            await _close(reader.spools, error_in_flight=True)
            raise
        await _close(reader.spools, error_in_flight=False)
        return response

    return handle


def _absent(value: str | UploadedFile) -> bool:
    # As FastAPI's form handling took them: an empty field, and a file input
    # sent with no file chosen (no name, no bytes).
    if isinstance(value, UploadedFile):
        return value.filename == "" and value.size == 0
    return value == ""


def uploaded_form(request: Request, model: type[_Model]) -> _Model:
    """The route's form, validated against ``model``.

    The last part of a name counts, and an absent one (:func:`_absent`) is
    missing, so a required field is refused and an optional one takes its
    default. Parts the model does not name are ignored. A failure is the 422
    ``validation_error`` of any other request, each ``loc`` under ``body``.
    """

    last: dict[str, str | UploadedFile] = dict(getattr(request.state, _STATE_ATTRIBUTE))
    values = {name: value for name, value in last.items() if not _absent(value)}
    try:
        return model.model_validate(values)
    except ValidationError as exc:
        raise validation_problem(
            [
                {**error, "loc": ("body", *error["loc"])}
                for error in exc.errors(include_url=False)
            ]
        ) from exc


# The form models the upload routes declare, by their component name.
_FORM_MODELS: dict[str, type[BaseModel]] = {}


def upload_form_openapi(model: type[BaseModel]) -> dict[str, Any]:
    """The ``openapi_extra`` of an upload route whose form is ``model``.

    FastAPI documents a request body the endpoint reads itself this way
    ("Path Operation Advanced Configuration"). The body is the component named
    by the model's ``title``, which :func:`install_upload_openapi` adds. The
    422 is declared too: FastAPI adds it by itself only to a route with a
    parameter or a body field.
    """

    title = model.model_config.get("title")
    assert title is not None, "a form model names its component in its title"
    _FORM_MODELS[title] = model
    return {
        "requestBody": {
            "content": {
                "multipart/form-data": {
                    "schema": {"$ref": f"#/components/schemas/{title}"}
                }
            },
            "required": True,
        },
        "responses": {"422": {"description": "Validation Error"}},
    }


def _component(model: type[BaseModel]) -> dict[str, Any]:
    schema = model.model_json_schema()
    for field in schema["properties"].values():
        # Pydantic writes a ``None`` default, which FastAPI's form schema left
        # out.
        if "default" in field and field["default"] is None:
            del field["default"]
    return schema


def install_upload_openapi(app: FastAPI) -> None:
    """Add to ``app``'s OpenAPI document the form each upload route refers to.

    It replaces ``app.openapi`` as FastAPI's "Extending OpenAPI" shows.
    """

    generate = app.openapi

    def openapi() -> dict[str, Any]:
        schema = generate()
        schemas = schema["components"]["schemas"]
        for path_item in schema["paths"].values():
            for operation in path_item.values():
                reference = (
                    operation.get("requestBody", {})
                    .get("content", {})
                    .get("multipart/form-data", {})
                    .get("schema", {})
                    .get("$ref", "")
                )
                title = reference.rpartition("/")[2]
                if title in _FORM_MODELS:
                    schemas[title] = _component(_FORM_MODELS[title])
        return schema

    app.openapi = openapi  # type: ignore[method-assign]
