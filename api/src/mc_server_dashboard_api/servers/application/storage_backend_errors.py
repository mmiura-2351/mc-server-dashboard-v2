"""Whether an error came from the storage backend's S3 client.

A leaf: it imports no other ``servers.application`` module, so any use case can
ask the question without depending on another.
"""

from __future__ import annotations


def is_storage_backend_error(exc: BaseException) -> bool:
    """Whether ``exc`` originates from the storage backend's S3 client (botocore).

    Detected by module name, so the servers application layer keeps no dependency
    on the storage adapter's S3 library. Covers both ``botocore`` and its async
    wrapper ``aiobotocore``.
    """

    return any(
        cls.__module__.split(".", 1)[0] in ("botocore", "aiobotocore")
        for cls in type(exc).__mro__
    )
