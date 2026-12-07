"""Every image the bundled deployment builds is named after its project (#3297).

Docker image names are global to the daemon: compose scopes containers and
volumes by project, and ``compose.yaml`` derives its network names from the
project (#2609), but an ``image:`` literal is the same name in every project. A
probe stack brought up from this file under another project name
(``docker compose -p <probe> up --build``, docs/dev/AGENTS.md Section 1)
therefore rebuilt and retagged the very images the live ``mcsd`` project runs,
and that project's next container recreation started from the probe's build.

Static text parsing, like the other ``compose.yaml`` guards in this suite
(``test_compose_log_rotation``): the api has no YAML dependency, and
``docker compose config`` would need the docker CLI.
"""

from __future__ import annotations

import re
from pathlib import Path

_COMPOSE_FILE = Path(__file__).resolve().parents[2] / "compose.yaml"

# Renders `mcsd-<name>:<tag>` for the pinned project and `<probe>-<name>:<tag>`
# for any other, the same fallback the network names use.
_PROJECT_SCOPED_IMAGE = re.compile(
    r"^    image: \$\{COMPOSE_PROJECT_NAME:-mcsd\}-[\w.-]+:[\w.-]+$", re.MULTILINE
)
_BUILD = re.compile(r"^    build:", re.MULTILINE)


def _service_blocks() -> dict[str, str]:
    """Each service under the top-level ``services:`` key, by name."""

    lines = _COMPOSE_FILE.read_text().splitlines(keepends=True)
    start = lines.index("services:\n") + 1
    end = next(
        (
            i
            for i in range(start, len(lines))
            if lines[i].strip() and not lines[i].startswith(" ")
        ),
        len(lines),
    )
    blocks: dict[str, list[str]] = {}
    body: list[str] = []
    for line in lines[start:end]:
        header = re.fullmatch(r"  ([\w.-]+):\n", line)
        if header:
            body = blocks.setdefault(header.group(1), [])
        else:
            body.append(line)
    return {name: "".join(body) for name, body in blocks.items()}


def test_every_built_image_is_named_after_the_project() -> None:
    built = {
        name: block for name, block in _service_blocks().items() if _BUILD.search(block)
    }
    assert {"migrate", "api", "worker", "relay"} <= built.keys()
    literal = sorted(
        name for name, block in built.items() if not _PROJECT_SCOPED_IMAGE.search(block)
    )
    assert literal == []
