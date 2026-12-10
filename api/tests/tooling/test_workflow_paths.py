"""The api, webui and worker workflows run whenever a file their tests read changes.

Some tests read files outside their own module. A file can be another module's
copy of a contract the test pins, a deployment file, or a script under test.
These workflows are path-filtered, so a change to such a file alone would
otherwise never run the test that reads it (issues #3929, #4795).

The scan treats every double-quoted string literal in a module's tests as a
path. api tests spell it from the repo root, as literals joined by ``/``. webui
and worker tests spell it from the test file's own directory, as
``resolve(import.meta.dirname, ...)``, ``import.meta.glob`` and ``go test``
resolve it, and Go passes the pieces to ``filepath.Join``, so there a ``,``
joins them. A literal that names a file git tracks counts as a read; an
untracked file never does, so every checkout gets the same answer. A literal
that names a tracked file without reading it goes in ``_NOT_READS``. Known
limit: a path spelled with a variable, a template or a call other than the ones
above is not seen, and neither is a directory or a read in a helper module
rather than in a test file.

This guard runs in the api suite, so the api workflow lists the other two
workflows and their test files.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

# Literals in the scanned tests that name a tracked file but are not reads of
# it, each with the test it is in.
_NOT_READS: frozenset[str] = frozenset()

_API = ".github/workflows/api.yml"

# Each path-filtered workflow and the test files it runs.
_TESTS: dict[str, tuple[str, ...]] = {
    _API: ("api/tests/**/*.py",),
    ".github/workflows/webui.yml": (
        "webui/src/**/*.test.ts",
        "webui/src/**/*.test.tsx",
    ),
    ".github/workflows/worker.yml": ("worker/**/*_test.go",),
}


def _tracked() -> set[str]:
    listing = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout
    return set(listing.split("\0")) - {""}


def _repo_files(source: str, tracked: set[str], start: str, join: str) -> set[str]:
    # A path can be spelled as literals joined by `join`: join them first. A
    # `,` also joins unrelated neighbours, so each literal as written counts too.
    joined = re.sub(rf'"\s*{join}\s*"', "/", source)
    literals = re.findall(r'"([^"\n]+)"', source) + re.findall(r'"([^"\n]+)"', joined)
    return {os.path.normpath(os.path.join(start, lit)) for lit in literals} & tracked


def _test_files(workflow: str) -> list[Path]:
    return [test for pattern in _TESTS[workflow] for test in ROOT.glob(pattern)]


def _reads(workflow: str, tracked: set[str]) -> set[str]:
    read = set[str]()
    for test in _test_files(workflow):
        if workflow == _API:
            read |= _repo_files(test.read_text(), tracked, "", "/")
        else:
            start = test.parent.relative_to(ROOT).as_posix()
            read |= _repo_files(test.read_text(), tracked, start, ",")
    return read - _NOT_READS


def _filter_paths(workflow: str, trigger: str) -> list[str]:
    text = (ROOT / workflow).read_text()
    block = re.search(rf"^  {trigger}:\n((?:    .*\n)+)", text, re.MULTILINE)
    assert block is not None, trigger
    return re.findall(r'^      - "([^"]+)"$', block[1], re.MULTILINE)


_WILDCARDS = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*"}


def _listed(path: str, patterns: list[str]) -> bool:
    # GitHub's filter globs: `*` stays within one path segment, `**` crosses
    # `/`, and `**/` also matches no directory. The last pattern that matches
    # decides, and a `!` one excludes. GitHub's `?`, `+` and `[]` match
    # themselves here; no filter entry uses them.
    listed = False
    for pattern in patterns:
        glob = pattern.removeprefix("!")
        tokens = re.split(r"(\*\*/|\*\*|\*)", glob)
        regex = "".join(_WILDCARDS.get(token, re.escape(token)) for token in tokens)
        if re.fullmatch(regex, path):
            listed = glob == pattern
    return listed


@pytest.mark.parametrize(
    ("patterns", "path", "listed"),
    [
        # Names no tracked file, so the scan does not read this module's own cases.
        (["x.yml"], "x.yml", True),
        (["x.yml"], "x.yml.orig", False),
        # `*` stays within one path segment; `**` crosses `/`.
        (["web/*"], "web/x.ts", True),
        (["web/*"], "web/src/x.ts", False),
        (["web/**"], "web/src/x.ts", True),
        # `**/` matches no directory too.
        (["**/x.ts"], "x.ts", True),
        # The last pattern that matches decides, and a `!` one excludes.
        (["x.yml", "!x.yml"], "x.yml", False),
        (["web/**", "!web/*.json", "web/a.json"], "web/a.json", True),
        (["web/**", "!web/*.json"], "web/src/a.json", True),
    ],
)
def test_a_filter_lists_a_path_as_github_matches_it(
    patterns: list[str], path: str, listed: bool
) -> None:
    assert _listed(path, patterns) is listed


@pytest.mark.parametrize("workflow", _TESTS, ids=lambda workflow: Path(workflow).stem)
def test_a_workflow_runs_on_every_repo_file_its_tests_read(workflow: str) -> None:
    module = Path(workflow).stem
    read = _reads(workflow, _tracked())

    outside = {path for path in read if not path.startswith((f"{module}/", ".github/"))}
    assert outside, "the scan found no file it guards"
    if workflow == _API:
        # This guard is an api test, and it reads the other workflows' tests.
        read |= {
            test.relative_to(ROOT).as_posix()
            for other in _TESTS
            if other != _API
            for test in _test_files(other)
        }
    for trigger in ("pull_request", "push"):
        patterns = _filter_paths(workflow, trigger)
        unlisted = sorted(path for path in read if not _listed(path, patterns))
        assert unlisted == [], (
            f"{module} tests read {unlisted}, which the `{trigger}` paths of"
            f" {workflow} do not list: add each to both triggers"
        )
