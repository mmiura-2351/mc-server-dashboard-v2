"""The servers-side view of the loader build a start runs.

A ``.mrpack`` index names the mod loader's version. Nothing stores it for a
server: every start resolves the server JAR again, and with it the newest stable Fabric
loader or Forge's promoted build (recommended, else latest). The servers
domain/application may not import the versions context (import-linter contract), so they
depend on this narrow Port, as on :class:`VersionValidator`; the wiring binds it to a
version-catalog-backed adapter.
"""

from __future__ import annotations

import abc


class LoaderVersions(abc.ABC):
    """Port: the loader version a server's next start would run."""

    @abc.abstractmethod
    async def current(self, *, server_type: str, mc_version: str) -> str:
        """The loader version the catalog resolves for ``(server_type, mc_version)``.

        Fabric's loader version, or Forge's build number without the MC version.
        Raises :class:`~.version_validator.UnsupportedServerTypeError` for a type
        that runs no mod loader (vanilla, Paper), and
        :class:`~.version_validator.CatalogUnavailableError` when the version
        catalog cannot resolve it.
        """
