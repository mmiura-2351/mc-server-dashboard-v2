"""The ``User-Agent`` of the catalog adapters (issue #5132).

Modrinth asks for an agent that names the client and a way to reach whoever
runs it. The project URL is that contact, the same for every deployment.
:class:`ModrinthCatalog` and :class:`GeyserMcCatalog` both send it.
"""

USER_AGENT = (
    "mc-server-dashboard/2.0 (+https://github.com/mmiura-2351/mc-server-dashboard-v2)"
)
