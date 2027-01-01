"""The Java majors the platform may run a server of a Minecraft version on.

The Worker selects a server's runtime by this table (ARCHITECTURE.md Section 7.3).
The API holds the same table to refuse a plugin jar that none of the majors would
load. Both are pinned to ``proto/contract/java_runtime.json``.
"""

from __future__ import annotations

import re

# Each bracket covers the Minecraft versions up to its newest, inclusive, that the
# bracket before it does not, most-preferred major first.
_BRACKETS: tuple[tuple[tuple[int, int, int], tuple[int, ...]], ...] = (
    ((1, 7, 9), (7,)),
    ((1, 16, 5), (8, 11)),
    ((1, 17, 1), (16,)),
    ((1, 20, 4), (17,)),
    ((1, 21, 11), (21,)),
)

# The majors of a Minecraft version newer than every bracket.
_NEWER_MAJORS: tuple[int, ...] = (25,)

# The suffix of a pre-release or release candidate, in each spelling a catalog
# lists: Mojang's ids as Paper lists them ("1.13-pre7", "1.21.9-rc1", "26.3-rc-3",
# "26.4-pre-3") and Forge's "1.7.10_pre4". One parses as the release it precedes.
_PRE_RELEASE = re.compile(r"[-_](?:pre|rc)-?[0-9]+$")


def java_majors_for(mc_version: str) -> tuple[int, ...]:
    """The Java majors a server of ``mc_version`` may run on, most-preferred first.

    Raises :class:`ValueError` for a string that is not a Minecraft version.
    """

    version = parse_minecraft_version(mc_version)
    for newest, majors in _BRACKETS:
        if version <= newest:
            return majors
    return _NEWER_MAJORS


def parse_minecraft_version(mc_version: str) -> tuple[int, int, int]:
    """Up to three dot-separated numbers, a missing one read as 0.

    Raises :class:`ValueError` for a string that is not a Minecraft version.
    """

    parts = _PRE_RELEASE.sub("", mc_version.strip()).split(".")
    numbers = [0, 0, 0]
    for i, part in enumerate(parts[:3]):
        if not (part.isascii() and part.isdigit()):
            raise ValueError(f"not a Minecraft version: {mc_version!r}")
        numbers[i] = int(part)
    return numbers[0], numbers[1], numbers[2]
