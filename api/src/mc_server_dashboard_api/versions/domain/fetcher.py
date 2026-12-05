"""The ``JsonFetcher`` seam: fetch a document over HTTP (FR-VER-2).

A narrow Port the catalog adapters depend on so the external HTTP layer is a
single replaceable boundary: the real adapter is httpx2-backed; tests inject a
fake that serves recorded fixture documents with no network. Keeping the
transport behind this Port is what lets the retry + cache-fallback wrapper
compose over it uniformly and lets the adapter tests run offline (the issue's
NO-live-network rule).

Most catalogs fetch JSON manifests; the Forge catalog also needs the raw text of
``maven-metadata.xml`` (issue #307), so the Port carries a sibling
:meth:`get_text` for non-JSON documents that flows through the same retry/cache
wrapper. The name is kept as ``JsonFetcher`` to avoid churning the many call
sites; treat it as a document fetcher.

Every read takes an optional ``validate``: the reader's own parse of the
document. It raises :class:`~.errors.UnknownVersionError` for a payload the
reader cannot use, and a fetcher that keeps copies keeps none that it raised on,
so such an answer does not replace a good copy (issue #4315).
"""

from __future__ import annotations

import abc
from collections.abc import Callable


class FetchError(Exception):
    """The document could not be fetched or read.

    Raised for a network failure, a non-2xx status, a body over the size cap, a
    200 that is not JSON from :meth:`JsonFetcher.get_json`, or a host the SSRF
    guard blocks.

    The retry/cache wrapper catches this to decide between a retry, a cached
    fallback, or surfacing a catalog-unavailable error (FR-VER-2).
    """


class FetchNotFoundError(FetchError):
    """The upstream returned HTTP 404 for the requested URL.

    Semantically distinct from a transport failure or a non-404 HTTP error: a 404
    is a definitive "this resource does not exist", not a transient outage. The
    retry/cache wrapper does not retry it; catalog adapters translate it to
    :class:`~.errors.UnknownVersionError` when the 404 URL was version-specific.
    """


class JsonFetcher(abc.ABC):
    """Port: GET a URL as JSON or raw text (a document fetcher)."""

    @abc.abstractmethod
    async def get_json(
        self, url: str, validate: Callable[[object], object] | None = None
    ) -> object:
        """Fetch ``url`` and return the parsed JSON, or raise :class:`FetchError`."""

    @abc.abstractmethod
    async def get_text(
        self, url: str, validate: Callable[[str], object] | None = None
    ) -> str:
        """Fetch ``url`` and return the response body as text (FR-VER-2).

        Used for non-JSON documents (the Forge ``maven-metadata.xml``); the
        catalog parses the text itself. Raises :class:`FetchError` on failure.
        """

    async def get_json_cached(
        self, url: str, validate: Callable[[object], object] | None = None
    ) -> object:
        """:meth:`get_json`, for a read that a recent copy of the document answers.

        For the version listings (issue #4097): a fetcher that holds a fresh copy
        may return it without asking the source. A lookup that picks a build or a
        digest uses :meth:`get_json`, so a start sees the source's latest (#1676).
        A fetcher that holds no copies fetches.
        """

        return await self.get_json(url, validate)

    async def get_text_cached(
        self, url: str, validate: Callable[[str], object] | None = None
    ) -> str:
        """:meth:`get_text`, on the terms of :meth:`get_json_cached`."""

        return await self.get_text(url, validate)
