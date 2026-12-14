"""The ``PlayerDirectory`` Port: a Java Edition username's account (issue #4984).

An operator adding a player to a group knows the player's username, while the
group keys the player by account uuid. This Port looks the username up so the
form can show the account's uuid and its own spelling of the name before
anything is written. It is implemented at the edge against Mojang's profile
lookup, so the servers context stays free of HTTP.
"""

from __future__ import annotations

import abc

from mc_server_dashboard_api.servers.domain.groups import Player


class PlayerDirectory(abc.ABC):
    """Port: find the Java Edition account that has a username."""

    @abc.abstractmethod
    async def find_java_player(self, name: str) -> Player | None:
        """The account's uuid and its spelling of ``name``, or ``None``.

        ``None`` means no account has the name. Raises
        :class:`~mc_server_dashboard_api.servers.domain.errors.PlayerLookupFailedError`
        when the directory cannot answer.
        """
