"""The declared grpcio floor admits no version the generated stubs refuse.

Each ``*_pb2_grpc.py`` raises at import on a grpcio older than the
``GRPC_GENERATED_VERSION`` it embeds, and that version moves whenever a newer
grpcio-tools regenerates the stubs. Every install in the repository uses the
lock, so nothing else notices a floor left behind (issue #4221).
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

_API_ROOT = Path(__file__).resolve().parents[2]


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def test_the_grpcio_floor_is_not_below_what_the_stubs_require() -> None:
    project = tomllib.loads((_API_ROOT / "pyproject.toml").read_text())["project"]
    requirements = "\n".join(project["dependencies"])
    (floor,) = re.findall(r"^grpcio>=([\d.]+)", requirements, re.MULTILINE)

    stubs = sorted((_API_ROOT / "src" / "mcsd").glob("*/v1/*_pb2_grpc.py"))
    assert stubs, "found no generated gRPC stub"
    for stub in stubs:
        (required,) = re.findall(
            r"^GRPC_GENERATED_VERSION = '(.+)'$", stub.read_text(), re.MULTILINE
        )
        assert _version(floor) >= _version(required), (
            f"{stub.name} refuses grpcio below {required}, but api/pyproject.toml"
            f" admits {floor}: raise the grpcio floor to {required}, then `uv lock`"
        )
