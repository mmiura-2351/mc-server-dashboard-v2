#!/usr/bin/env python3
"""Each path-filtered workflow runs whenever a file its tests read changes.

Some api, webui and worker tests read files outside their own module. A file
can be another module's copy of a contract the test pins, a deployment file, or
a script under test. These workflows are path-filtered, so a change to such a
file alone would otherwise never run the test that reads it (issues #3929,
#4795). This check fails until each workflow's ``pull_request`` and ``push``
paths list every file its tests read.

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

It runs in the unfiltered sanity workflow, because the PR that has to fail it
can touch only a test or a workflow, and no path-filtered workflow runs on
every such PR.

Pure standard library and git; runs under any Python 3.9+. Exit status is
non-zero when a workflow does not list a file its tests read.

Run ``scripts/check_workflow_paths.py --self-test`` to exercise the glob matcher
and the literal scan against fixtures (not the real tree).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Literals in the scanned tests that name a tracked file but are not reads of
# it, each with the test it is in.
_NOT_READS: frozenset[str] = frozenset()

# Each path-filtered workflow: the test files it runs, whether they spell a
# path from the repo root rather than from their own directory, and what joins
# the literal pieces of one path.
_WORKFLOWS: dict[str, tuple[tuple[str, ...], bool, str]] = {
    ".github/workflows/api.yml": (("api/tests/**/*.py",), True, "/"),
    # vitest's own `include` (webui/vite.config.ts).
    ".github/workflows/webui.yml": (
        (
            "webui/src/**/*.test.ts",
            "webui/src/**/*.test.tsx",
            "webui/src/**/*.spec.ts",
            "webui/src/**/*.spec.tsx",
        ),
        False,
        ",",
    ),
    ".github/workflows/worker.yml": (("worker/**/*_test.go",), False, ","),
}


def _tracked(root: Path) -> set[str]:
    listing = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True, text=True
    ).stdout
    return set(listing.split("\0")) - {""}


def _repo_files(source: str, tracked: set[str], start: str, join: str) -> set[str]:
    # A path can be spelled as literals joined by `join`: join them first. A
    # `,` also joins unrelated neighbours, so each literal as written counts too.
    joined = re.sub(rf'"\s*{join}\s*"', "/", source)
    literals = re.findall(r'"([^"\n]+)"', source) + re.findall(r'"([^"\n]+)"', joined)
    return {os.path.normpath(os.path.join(start, lit)) for lit in literals} & tracked


def _reads(root: Path, workflow: str, tracked: set[str]) -> set[str]:
    patterns, from_root, join = _WORKFLOWS[workflow]
    read: set[str] = set()
    for pattern in patterns:
        for test in root.glob(pattern):
            start = "" if from_root else test.parent.relative_to(root).as_posix()
            read |= _repo_files(test.read_text(encoding="utf-8"), tracked, start, join)
    return read - _NOT_READS


def _filter_paths(text: str, trigger: str) -> list[str] | None:
    block = re.search(rf"^  {trigger}:\n((?:    .*\n)+)", text, re.MULTILINE)
    if block is None:
        return None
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


def find_problems(root: Path) -> list[str]:
    tracked = _tracked(root)
    problems: list[str] = []
    for workflow in _WORKFLOWS:
        module = Path(workflow).stem
        read = _reads(root, workflow, tracked)
        if not any(not path.startswith(f"{module}/") for path in read):
            problems.append(f"the scan of {module} tests found no file it guards")
        text = (root / workflow).read_text(encoding="utf-8")
        for trigger in ("pull_request", "push"):
            patterns = _filter_paths(text, trigger)
            if patterns is None:
                problems.append(f"{workflow} has no `{trigger}` trigger to read")
                continue
            unlisted = sorted(path for path in read if not _listed(path, patterns))
            if unlisted:
                problems.append(
                    f"{module} tests read {unlisted}, which the `{trigger}` paths"
                    f" of {workflow} do not list: add each to both triggers"
                )
    return problems


def main() -> int:
    problems = find_problems(ROOT)
    if problems:
        print("check-workflow-paths found unlisted reads:", file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        return 1
    print(f"check-workflow-paths: OK ({len(_WORKFLOWS)} workflows)")
    return 0


def _self_test() -> int:
    failures: list[str] = []

    matcher_cases = [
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
    ]
    for patterns, path, want in matcher_cases:
        if _listed(path, patterns) is not want:
            failures.append(f"_listed({path!r}, {patterns!r}): expected {want}")

    tracked = {"compose.yaml", "api/src/ops.py", "webui/src/a.json"}
    scan_cases: list[tuple[str, str, str, set[str]]] = [
        # api: from the repo root, pieces joined by `/`.
        ('ROOT / "webui" / "src" / "a.json"', "", "/", {"webui/src/a.json"}),
        # webui: from the test file's directory.
        ('resolve(dir, "../../api/src/ops.py")', "webui/src", ",", {"api/src/ops.py"}),
        # worker: Go's filepath.Join pieces, joined by `,`, and a literal as
        # written that a `,` join would merge with its neighbour.
        (
            'filepath.Join("..", "..", "compose.yaml")',
            "worker/cmd",
            ",",
            {"compose.yaml"},
        ),
        ('{"name", "../../compose.yaml"}', "worker/cmd", ",", {"compose.yaml"}),
        # An untracked file is never a read.
        ('"../../.env"', "worker/cmd", ",", set()),
    ]
    for source, start, join, want_files in scan_cases:
        got = _repo_files(source, tracked, start, join)
        if got != want_files:
            failures.append(
                f"_repo_files({source!r}): expected {want_files}, got {got}"
            )

    if failures:
        print("check_workflow_paths --self-test FAILED:", file=sys.stderr)
        for failure in failures:
            print(f"  {failure}", file=sys.stderr)
        return 1
    print("check_workflow_paths --self-test: OK")
    return 0


if __name__ == "__main__":
    if "--self-test" in sys.argv[1:]:
        sys.exit(_self_test())
    sys.exit(main())
