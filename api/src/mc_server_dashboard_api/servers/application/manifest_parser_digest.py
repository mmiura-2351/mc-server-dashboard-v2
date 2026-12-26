"""Which code read a plugin row's manifest facts.

``MANIFEST_PARSER`` is a digest of the source of ``plugin_manifest.py`` and of every
project module it imports, directly or not. It is stored with the facts a parse gives,
so rows that another version of that code wrote can be told apart and read again
(``plugin_facts.py``). The set is walked from the import statements, so nobody keeps a
list: it can hold a module that decides nothing, which costs a parse more, never the
other way round.
"""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path

_SOURCE_ROOT = Path(__file__).parents[3]
_PACKAGE = __name__.partition(".")[0]


def _source(module: str) -> Path | None:
    path = _SOURCE_ROOT.joinpath(*module.split("."))
    for candidate in (path.with_suffix(".py"), path / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def parser_sources() -> dict[str, bytes]:
    """The source of each project module the manifest parser is made of, by name."""

    sources: dict[str, bytes] = {}
    pending = [f"{__name__.rpartition('.')[0]}.plugin_manifest"]
    while pending:
        module = pending.pop()
        if module in sources or module.partition(".")[0] != _PACKAGE:
            continue
        path = _source(module)
        if path is None:
            continue  # a name imported from a module, not a module
        sources[module] = path.read_bytes()
        pending.append(module.rpartition(".")[0])
        for node in ast.walk(ast.parse(sources[module])):
            if isinstance(node, ast.Import):
                pending += [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                pending.append(node.module)
                pending += [f"{node.module}.{alias.name}" for alias in node.names]
    return sources


def _digest() -> str:
    digest = hashlib.sha256()
    for _, source in sorted(parser_sources().items()):
        digest.update(hashlib.sha256(source).digest())
    return digest.hexdigest()


MANIFEST_PARSER = _digest()
