"""The Java majors of a Minecraft version are the Worker's, pinned to
``proto/contract/java_runtime.json``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mc_server_dashboard_api.servers.domain import java_runtime
from mc_server_dashboard_api.servers.domain.java_runtime import java_majors_for

_CONTRACT = (
    Path(__file__).resolve().parents[3] / "proto" / "contract" / "java_runtime.json"
)


def test_the_table_and_the_parser_are_the_contract_s() -> None:
    contract = json.loads(_CONTRACT.read_text())

    assert [
        (
            java_runtime.parse_minecraft_version(bracket["newest_minecraft_version"]),
            tuple(bracket["java_majors"]),
        )
        for bracket in contract["brackets"]
    ] == list(java_runtime._BRACKETS)
    assert java_runtime._NEWER_MAJORS == tuple(contract["newer_java_majors"])
    for vector in contract["vectors"]:
        if vector["java_majors"] is None:
            with pytest.raises(ValueError):
                java_majors_for(vector["minecraft_version"])
        else:
            assert java_majors_for(vector["minecraft_version"]) == tuple(
                vector["java_majors"]
            ), vector["minecraft_version"]
