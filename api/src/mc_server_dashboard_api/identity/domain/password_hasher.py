"""The ``PasswordHasher`` Port: one-way password hashing (FR-AUTH-3).

The domain never depends on a concrete KDF: ``auth.password.hash`` selects the
adapter (CONFIGURATION.md Section 5.3). The algorithm generates and embeds the
per-user salt itself, so the Port takes only the plaintext.

The methods are ``async`` because the KDF is slow and CPU-bound: the adapters run
it on a worker thread, so it does not stall the event loop.
"""

from __future__ import annotations

import abc


class PasswordHasher(abc.ABC):
    """Port: hashes a plaintext password into a self-describing hash string."""

    @abc.abstractmethod
    async def hash(self, plaintext: str) -> str:
        """Return a storable hash of ``plaintext`` (salt embedded by the KDF).

        When the hasher itself fails (e.g. out of memory), it raises
        :class:`PasswordVerificationUnavailableError`.
        """

    @abc.abstractmethod
    async def verify(self, plaintext: str, password_hash: str) -> bool:
        """Return whether ``plaintext`` matches ``password_hash`` (FR-AUTH-2).

        A corrupt ``password_hash`` matches nothing, so it returns ``False``. When
        the hasher itself fails and cannot judge the password (e.g. out of
        memory), it raises :class:`PasswordVerificationUnavailableError` instead
        of returning ``False``.
        """
