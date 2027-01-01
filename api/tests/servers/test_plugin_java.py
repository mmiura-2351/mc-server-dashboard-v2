"""A Paper plugin's jar is judged by the descriptor Paper reads for the version."""

from __future__ import annotations

import io
import zipfile

import pytest

from mc_server_dashboard_api.servers.application.plugin_java import (
    PluginJavaIncompatibleError,
    refuse_newer_java,
)
from mc_server_dashboard_api.servers.domain.value_objects import ServerType


def _class(java: int) -> bytes:
    """A class file's header for ``java``, then a stand-in body."""

    return b"\xca\xfe\xba\xbe\x00\x00" + (java + 44).to_bytes(2, "big") + bytes(16)


def _two_descriptor_jar() -> bytes:
    """HuskHomes 4.5.5's shape: a ``plugin.yml`` main for Java 16 beside a
    ``paper-plugin.yml`` main and loader for a newer Java (17 in HuskHomes; 21 here,
    so that a server that reads it refuses)."""

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("plugin.yml", "name: Homes\nmain: homes.BukkitHomes\n")
        zf.writestr(
            "paper-plugin.yml",
            "name: Homes\nmain: homes.PaperHomes\nloader: homes.PaperHomesLoader\n",
        )
        zf.writestr("homes/BukkitHomes.class", _class(16))
        zf.writestr("homes/PaperHomes.class", _class(21))
        zf.writestr("homes/PaperHomesLoader.class", _class(21))
    return buf.getvalue()


def test_a_jar_is_judged_by_the_descriptor_paper_reads() -> None:
    jar = _two_descriptor_jar()

    # Paper 1.17.1 reads no paper-plugin.yml; its Java 16 loads the plugin.yml main.
    refuse_newer_java(jar, server_type=ServerType.PAPER, mc_version="1.17.1")

    # Paper 1.20.4 reads the paper-plugin.yml, whose classes its Java 17 cannot load.
    with pytest.raises(PluginJavaIncompatibleError) as refused:
        refuse_newer_java(jar, server_type=ServerType.PAPER, mc_version="1.20.4")
    assert (refused.value.required_java, refused.value.server_java) == (21, 17)
