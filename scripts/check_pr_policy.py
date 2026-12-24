#!/usr/bin/env python3
"""Check a pull request against the rules a machine can decide.

The rules are those of docs/dev/CONTRIBUTING.md Sections 5 and 9:

1. ``labels``: exactly one category label. ``security``, ``upgrade-note``
   and any other label do not count.
2. ``upgrade-note``: the ``upgrade-note`` label if and only if the body has a
   ``## Upgrade note`` section.
3. ``title``: no trailing period and no conventional-commit prefix.
4. ``body``: the ``## Why``, ``## What changed``, ``## Done when`` and
   ``## Verification`` sections, and at most 40 lines from the first ``##``
   heading to the end.
5. ``comment``: no comment or docstring on an added line cites an issue or
   pull request of this repository, as ``#N`` or as a link to it. An upstream
   ``owner/repo#N``, every other number, and a number that a comment on a
   removed line already cites pass.

A pull request opened by a bot is exempt from rules 3 and 4.

The pr-policy workflow runs it on every pull request with the pull request as
the API returns it and the merge commit's diff against its first parent. The
fields come from a JSON file and the diff from git, so the script itself never
writes and never calls the network.

A comment is found by lexing the whole head file: ``tokenize`` and ``ast`` for Python,
and a small state machine for the other languages, so ``#`` inside a string is not a
comment and a line inside a block comment or a docstring is. Markdown is documentation,
not code; lockfiles are generated, and the paths in ``_NOT_COMMENTED_CODE`` are
generated, vendored or documents. A language not in ``_family`` is not checked.

Pure standard library and git; runs under any Python 3.9+. Exit status is
non-zero when the pull request breaks a rule.

Run ``scripts/check_pr_policy.py --self-test`` to exercise the rules against
fixtures (no git, no network).
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import re
import subprocess
import sys
import tokenize

CATEGORY_LABELS = (
    "breaking",
    "feature-request",
    "enhancement",
    "bug",
    "documentation",
    "dependencies",
    "chore",
)
UPGRADE_NOTE_LABEL = "upgrade-note"
UPGRADE_NOTE_SECTION = "Upgrade note"
REQUIRED_SECTIONS = ("Why", "What changed", "Done when", "Verification")
MAX_BODY_LINES = 40

# Generated or vendored code, which Section 9 does not cover, and docs/, which
# holds documents and their mockups.
_NOT_COMMENTED_CODE = (
    "docs/",
    "api/src/mcsd/",
    "api/src/mc_server_dashboard_api/static/docs/",
    "relay/internal/genproto/",
    "worker/internal/controlplane/mcsd/",
    "webui/src/api/schema.ts",
)

_HEADING = re.compile(r"^## (?P<name>.+?)\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
# A Conventional Commits type is one noun, with an optional scope and `!`.
_CONVENTIONAL_PREFIX = re.compile(r"^[A-Za-z]+(\([^()]*\))?!?: ")
# `#N` not glued to a word, a path or an entity: `owner/repo#N` is upstream.
_ISSUE_NUMBER = re.compile(r"(?<![\w/&#])#\d+(?!\w)")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def check_labels(labels: list[str]) -> list[str]:
    categories = [name for name in labels if name in CATEGORY_LABELS]
    if len(categories) == 1:
        return []
    found = ", ".join(categories) if categories else "none"
    return [
        f"labels: {len(categories)} category labels ({found}); a pull request "
        f"carries exactly one of {', '.join(CATEGORY_LABELS)} (Section 5)"
    ]


def headings(body: str) -> list[tuple[int, str]]:
    """The ``##`` headings outside code fences, with their 0-based line index."""
    found: list[tuple[int, str]] = []
    fenced = False
    for index, line in enumerate(_body_lines(body)):
        if _FENCE.match(line):
            fenced = not fenced
            continue
        match = None if fenced else _HEADING.match(line)
        if match:
            found.append((index, match.group("name")))
    return found


def _body_lines(body: str) -> list[str]:
    lines = body.replace("\r\n", "\n").split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def check_upgrade_note(labels: list[str], body: str) -> list[str]:
    labelled = UPGRADE_NOTE_LABEL in labels
    sectioned = any(name == UPGRADE_NOTE_SECTION for _, name in headings(body))
    if labelled and not sectioned:
        return [
            f"upgrade-note: the {UPGRADE_NOTE_LABEL} label without a "
            f"'## {UPGRADE_NOTE_SECTION}' section; each requires the other (Section 5)"
        ]
    if sectioned and not labelled:
        return [
            f"upgrade-note: a '## {UPGRADE_NOTE_SECTION}' section without the "
            f"{UPGRADE_NOTE_LABEL} label; each requires the other (Section 5)"
        ]
    return []


def check_title(title: str) -> list[str]:
    errors: list[str] = []
    if title.rstrip().endswith("."):
        errors.append("title: ends with a period (Section 5)")
    match = _CONVENTIONAL_PREFIX.match(title)
    if match:
        errors.append(
            f"title: starts with the conventional-commit prefix "
            f"'{match.group(0).strip()}' (Section 5)"
        )
    return errors


def check_body(body: str) -> list[str]:
    errors: list[str] = []
    found = headings(body)
    names = {name for _, name in found}
    for section in REQUIRED_SECTIONS:
        if section not in names:
            errors.append(f"body: no '## {section}' section (Section 5)")
    lines = _body_lines(body)
    start = found[0][0] if found else 0
    count = len(lines) - start
    if count > MAX_BODY_LINES:
        errors.append(
            f"body: {count} lines from the first '##' heading to the end; at most "
            f"{MAX_BODY_LINES}, and longer evidence goes in a PR comment (Section 5)"
        )
    return errors


def citations(text: str, repo: str) -> list[str]:
    """The references in ``text`` to an issue or pull request of ``repo``."""
    url = re.compile(
        rf"github\.com/{re.escape(repo)}/(?:issues|pull)/\d+", re.IGNORECASE
    )
    return _ISSUE_NUMBER.findall(text) + url.findall(text)


def _number(ref: str) -> int:
    return int(re.findall(r"\d+", ref)[-1])


def _family(path: str, text: str) -> str | None:
    name = path.rsplit("/", 1)[-1]
    if name in ("Makefile", "Dockerfile", ".gitignore", ".dockerignore"):
        return "hash"
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    if ext in ("py", "pyi"):
        return "python"
    if ext == "go":
        return "go"
    if ext in ("ts", "tsx", "js", "mjs", "cjs", "proto"):
        return "slash"
    if ext in ("css", "sql"):
        return ext
    if ext in ("sh", "bash", "yml", "yaml", "toml"):
        return "hash"
    if not ext and text.startswith("#!"):
        shebang = text.split("\n", 1)[0]
        if "python" in shebang:
            return "python"
        if shebang.endswith("sh"):
            return "hash"
    return None


# family -> (line-comment markers, block-comment delimiters,
#            {quote: (spans lines, backslash escapes)})
_LEXERS: dict[str, tuple[tuple[str, ...], tuple[str, str] | None, dict[str, tuple[bool, bool]]]] = {
    "hash": (("#",), None, {"'": (False, True), '"': (False, True)}),
    "slash": (
        ("//",),
        ("/*", "*/"),
        {"'": (False, True), '"': (False, True), "`": (True, True)},
    ),
    "go": (
        ("//",),
        ("/*", "*/"),
        {"'": (False, True), '"': (False, True), "`": (True, False)},
    ),
    "css": ((), ("/*", "*/"), {"'": (False, True), '"': (False, True)}),
    "sql": (("--",), ("/*", "*/"), {"'": (True, False)}),
}


def _lex(text: str, family: str) -> dict[int, str]:
    """The comment text on each 1-based line of ``text``, markers stripped."""
    markers, block, quotes = _LEXERS[family]
    found: dict[int, list[str]] = {}
    lineno, i, n = 1, 0, len(text)
    while i < n:
        char = text[i]
        if char == "\n":
            lineno += 1
            i += 1
        elif block and text.startswith(block[0], i):
            end = text.find(block[1], i + len(block[0]))
            end = n if end == -1 else end
            for offset, part in enumerate(text[i + len(block[0]) : end].split("\n")):
                found.setdefault(lineno + offset, []).append(part)
            lineno += text.count("\n", i, end)
            i = end + len(block[1])
        elif any(text.startswith(m, i) for m in markers) and (
            # A shell or YAML `#` opens a comment only after whitespace.
            family != "hash" or i == 0 or text[i - 1].isspace()
        ):
            marker = next(m for m in markers if text.startswith(m, i))
            end = text.find("\n", i)
            end = n if end == -1 else end
            found.setdefault(lineno, []).append(text[i + len(marker) : end])
            i = end
        elif char in quotes:
            spans_lines, escapes = quotes[char]
            j = i + 1
            while j < n and text[j] != char:
                if text[j] == "\n":
                    if not spans_lines:
                        break
                    lineno += 1
                elif escapes and text[j] == "\\":
                    lineno += text[j + 1 : j + 2] == "\n"
                    j += 1
                j += 1
            i = j + 1 if j < n and text[j] == char else j
        else:
            i += 1
    return {line: " ".join(parts) for line, parts in found.items()}


def _python_comments(text: str) -> dict[int, str]:
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
        tree = ast.parse(text)
    except (SyntaxError, tokenize.TokenError, ValueError):
        return _lex(text, "hash")
    found: dict[int, str] = {}
    for token in tokens:
        if token.type == tokenize.COMMENT:
            found[token.start[0]] = token.string[1:]
    lines = text.split("\n")
    # A string that stands alone as a statement is a docstring: a module's,
    # a class's or a function's, or an attribute's below its assignment.
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            for line in range(node.lineno, (node.end_lineno or node.lineno) + 1):
                found[line] = (found.get(line, "") + " " + lines[line - 1]).strip()
    return found


def comments(path: str, text: str) -> dict[int, str]:
    """The comment and docstring text on each line of the file at ``path``."""
    if path.startswith(_NOT_COMMENTED_CODE):
        return {}
    family = _family(path, text)
    if family is None:
        return {}
    if family == "python":
        return _python_comments(text)
    return _lex(text, family)


def changed_lines(diff: str) -> tuple[dict[str, set[int]], dict[str, set[int]]]:
    """The lines each file loses and gains in a ``-U0`` unified diff.

    The first map holds base-side line numbers by base path, the second
    head-side line numbers by head path.
    """
    removed: dict[str, set[int]] = {}
    added: dict[str, set[int]] = {}
    old: str | None = None
    new: str | None = None
    # A hunk's own lines are skipped by count: a removed `-- x` or an added
    # `++ x` would otherwise read as a file header.
    pending = 0
    for line in diff.split("\n"):
        if pending:
            pending -= not line.startswith("\\")
            continue
        # git ends a header with a tab when the path holds a space.
        target = line[4:].rstrip("\t")
        hunk = _HUNK.match(line)
        if line.startswith("--- "):
            old = target[2:] if target.startswith("a/") else None
        elif line.startswith("+++ "):
            new = target[2:] if target.startswith("b/") else None
        elif hunk:
            sides = ((old, hunk[1], hunk[2], removed), (new, hunk[3], hunk[4], added))
            for path, start, count, into in sides:
                first, size = int(start), int(count or "1")
                pending += size
                if path is not None and size:
                    into.setdefault(path, set()).update(range(first, first + size))
    return removed, added


def check_comments(
    added: dict[str, tuple[set[int], str]],
    removed: dict[str, tuple[set[int], str]],
    repo: str,
) -> list[str]:
    """Each map holds a path's changed line numbers and its content.

    ``added`` is on the head side and ``removed`` on the base side. A number
    that a comment on a removed line cites, in any file, is carried over: a
    re-worded or moved comment keeps it without a cleanup in passing.
    """
    carried = {
        _number(ref)
        for path, (lines, text) in removed.items()
        for line, comment in comments(path, text).items()
        if line in lines
        for ref in citations(comment, repo)
    }
    errors: list[str] = []
    for path, (lines, text) in sorted(added.items()):
        found = comments(path, text)
        for line in sorted(lines & found.keys()):
            for ref in citations(found[line], repo):
                if _number(ref) in carried:
                    continue
                errors.append(
                    f"comment: {path}:{line}: cites {ref}; a comment or docstring "
                    "cites no issue or pull request of this repository (Section 9)"
                )
    return errors


def check_pr(
    pr: dict,
    added: dict[str, tuple[set[int], str]],
    removed: dict[str, tuple[set[int], str]],
    repo: str,
) -> list[str]:
    labels = [label["name"] for label in pr.get("labels") or []]
    body = pr.get("body") or ""
    errors = check_labels(labels)
    errors += check_upgrade_note(labels, body)
    # A bot generates its title and body.
    if (pr.get("user") or {}).get("type") != "Bot":
        errors += check_title(pr.get("title") or "")
        errors += check_body(body)
    errors += check_comments(added, removed, repo)
    return errors


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ).stdout


def diff_files(
    base: str, head: str
) -> tuple[dict[str, tuple[set[int], str]], dict[str, tuple[set[int], str]]]:
    """The added and the removed lines, each with its side's file content."""
    diff = _git("diff", "--no-color", "--no-ext-diff", "-M", "-U0", base, head)
    removed, added = changed_lines(diff)
    return (
        {path: (lines, _git("show", f"{head}:{path}")) for path, lines in added.items()},
        {path: (lines, _git("show", f"{base}:{path}")) for path, lines in removed.items()},
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--pr", help="the pull request as JSON, as the REST API returns it")
    parser.add_argument("--repo", help="owner/name of this repository")
    parser.add_argument("--base", help="the git revision the pull request merges into")
    parser.add_argument("--head", help="the git revision with the pull request merged")
    args = parser.parse_args()
    if args.self_test:
        return _self_test()
    if not (args.pr and args.repo and args.base and args.head):
        parser.error("--pr, --repo, --base and --head are required")
    with open(args.pr, encoding="utf-8") as handle:
        pr = json.load(handle)
    errors = check_pr(pr, *diff_files(args.base, args.head), args.repo)
    if errors:
        print(
            f"pr-policy: #{pr.get('number')} breaks docs/dev/CONTRIBUTING.md:",
            file=sys.stderr,
        )
        for error in errors:
            print(f"  {error}", file=sys.stderr)
        return 1
    print(f"pr-policy: #{pr.get('number')} OK")
    return 0


def _self_test() -> int:
    """Exercise every rule against fixtures (no git, no network)."""
    failures: list[str] = []
    repo = "owner/project"

    def expect(name: str, got: list[str], flagged: bool) -> None:
        if bool(got) != flagged:
            want = "a violation" if flagged else "no violation"
            failures.append(f"{name}: expected {want}, got {got!r}")

    def body(*sections: str, extra: int = 0) -> str:
        parts = ["Refs #1", ""]
        for section in sections:
            parts += [f"## {section}", "", "Text.", ""]
        return "\n".join(parts + ["filler"] * extra)

    full = body(*REQUIRED_SECTIONS)
    noted = body(*REQUIRED_SECTIONS, UPGRADE_NOTE_SECTION)

    # labels: one category; security, upgrade-note and the rest beside it.
    expect("labels one", check_labels(["bug"]), False)
    expect("labels none", check_labels([]), True)
    expect("labels two", check_labels(["bug", "enhancement"]), True)
    expect("labels security only", check_labels(["security"]), True)
    expect(
        "labels beside",
        check_labels(["dependencies", "security", "upgrade-note", "supply-chain-cooldown"]),
        False,
    )

    # upgrade-note: each requires the other; a fenced heading is not a section.
    expect("note both", check_upgrade_note(["bug", "upgrade-note"], noted), False)
    expect("note neither", check_upgrade_note(["bug"], full), False)
    expect("note label only", check_upgrade_note(["bug", "upgrade-note"], full), True)
    expect("note section only", check_upgrade_note(["bug"], noted), True)
    fenced = full + "\n```\n## Upgrade note\n```\n"
    expect("note fenced", check_upgrade_note(["bug", "upgrade-note"], fenced), True)

    # title
    expect("title plain", check_title("Add the pr-policy workflow"), False)
    expect("title version", check_title("Bump uv to 0.13.15"), False)
    expect("title colon later", check_title("Read `key: value` pairs"), False)
    expect("title period", check_title("Add the pr-policy workflow."), True)
    expect("title fix:", check_title("fix: add the workflow"), True)
    expect("title scope", check_title("chore(deps): Bump x from 1 to 2"), True)
    expect("title bang", check_title("feat!: drop the flag"), True)

    # body: the four sections, at most 40 lines from the first heading.
    expect("body full", check_body(full), False)
    expect("body missing", check_body(body("Why", "What changed", "Verification")), True)
    expect("body level 3", check_body(full.replace("## Why", "### Why")), True)
    expect(
        "body fenced",
        check_body(full.replace("## Why", "```\n## Why\n```")),
        True,
    )
    # Each section is four lines, and the filler follows the last one.
    at_limit = MAX_BODY_LINES - 4 * len(REQUIRED_SECTIONS)
    expect("body at limit", check_body(body(*REQUIRED_SECTIONS, extra=at_limit)), False)
    expect(
        "body over limit",
        check_body(body(*REQUIRED_SECTIONS, extra=at_limit + 1)),
        True,
    )
    expect(
        "body crlf and trailing blanks",
        check_body(body(*REQUIRED_SECTIONS, extra=at_limit).replace("\n", "\r\n") + "\r\n\r\n"),
        False,
    )

    # check_pr: a bot is exempt from the title and body rules.
    bot = {"title": "chore(deps): Bump x", "body": "", "labels": [{"name": "dependencies"}],
           "user": {"type": "Bot"}}
    got = check_pr(bot, {}, {}, repo)
    expect("bot body exempt", [e for e in got if e.startswith("body:")], False)
    expect("bot title exempt", [e for e in got if e.startswith("title:")], False)
    human = dict(bot, user={"type": "User"})
    got = check_pr(human, {}, {}, repo)
    expect("human body checked", [e for e in got if e.startswith("body:")], True)
    expect("human title checked", [e for e in got if e.startswith("title:")], True)

    # comment: what cites this repository, and what does not.
    def comment(path: str, text: str, line: int = 1) -> list[str]:
        return check_comments({path: ({line}, text)}, {}, repo)

    cases = [
        ("py hash", "a.py", "x = 1  # see #123\n", True),
        ("py paren", "a.py", "x = 1  # retried (#4713)\n", True),
        ("py string", "a.py", 'x = "#123"\n', False),
        ("py docstring", "a.py", 'def f():\n    """Do it.\n\n    Since #12.\n    """\n', True, 4),
        ("py attribute docstring", "a.py", 'class A:\n    x: int\n    """Since #12."""\n', True, 3),
        ("py call argument", "a.py", 'log(\n    "lost (#12)",\n)\n', False, 2),
        ("py upstream", "a.py", "x = 1  # pallets/flask#123\n", False),
        ("py port", "a.py", "PORT = 25565  # the default port, 25565\n", False),
        ("py shebang", "a.py", "#!/usr/bin/env python3\n", False),
        ("py directives", "a.py", "x = f()  # type: ignore[attr-defined]  # noqa: E501\n", False),
        ("py entity", "a.py", "x = 1  # &#123; is a brace\n", False),
        ("py url", "a.py", "# https://github.com/owner/project/pull/7\n", True),
        ("py upstream url", "a.py", "# https://github.com/other/project/issues/7\n", False),
        ("yaml pin", "w.yml", "uses: actions/checkout@3d3c42e5 # v7.0.1\n", False),
        ("yaml comment", "w.yml", "# Fixed in #123\n", True),
        ("yaml string", "w.yml", 'run: echo "a #123"\n', False),
        ("yaml image pin", "w.yml", "# postgres:17.6-alpine, pushed 2025-11-04\n", False),
        ("sh count", "a.sh", 'echo "$#" ${#arr[@]}\n', False),
        ("sh comment", "a.sh", "true # skip #9\n", True),
        ("Dockerfile syntax", "api/Dockerfile", "# syntax=docker/dockerfile:1.7\n", False),
        ("Dockerfile comment", "api/Dockerfile", "RUN true  # see #9\n", True),
        ("Makefile", "Makefile", "check: # gate, #9\n", True),
        ("go line", "a.go", "x := 1 // see #12\n", True),
        ("go directive", "a.go", "//go:build e2e\n", False),
        ("go nolint", "a.go", "x() //nolint:gosec // G204: fixed argv\n", False),
        ("go string", "a.go", 'x := "#12"\n', False),
        ("go raw string", "a.go", "x := `\n// #12\n`\n", False, 2),
        ("go block", "a.go", "/* first\n   since #12 */\n", True, 2),
        ("ts line", "a.ts", "const x = 1; // see #12\n", True),
        ("ts template", "a.ts", "const x = `\n// #12\n`;\n", False, 2),
        ("ts quote", "a.ts", "const x = '#12';\n", False),
        ("tsx jsx comment", "a.tsx", "<p>{/* see #12 */}</p>\n", True),
        ("tsx text", "a.tsx", "<p>Don't see #12</p>\n", False),
        ("ts directive", "a.ts", "// @ts-expect-error -- the type lags\n", False),
        ("sql comment", "m.sql", "SELECT 1; -- see #12\n", True),
        ("sql string", "m.sql", "SELECT '-- #12';\n", False),
        ("css comment", "a.css", "a { color: red; } /* see #12 */\n", True),
        ("markdown", "README.md", "See #12.\n", False),
        ("lockfile", "api/uv.lock", "# see #12\n", False),
        ("generated", "api/src/mcsd/controlplane/v1/x_pb2.py", "# see #12\n", False),
        ("shell shebang", ".githooks/pre-push", "#!/usr/bin/env bash\n# see #12\n", True, 2),
    ]
    for name, path, text, flagged, *line in cases:
        expect(f"comment {name}", comment(path, text, *line), flagged)
    expect(
        "comment line not added",
        check_comments({"a.py": ({2}, "x = 1  # see #123\ny = 2\n")}, {}, repo),
        False,
    )

    # A number a comment on a removed line already cites is carried over; a
    # number no removed comment cites is new.
    def cited(added: tuple[str, int, str], removed: tuple[str, int, str]) -> list[str]:
        (head_path, head_line, head), (base_path, base_line, base) = added, removed
        errors = check_comments(
            {head_path: ({head_line}, head)}, {base_path: ({base_line}, base)}, repo
        )
        return [error.split("cites ")[1].split(";")[0] for error in errors]

    carried_cases = [
        (
            "carried over on a re-worded line",
            ("a.py", 1, "x = 2  # retried, see #12\n"),
            ("a.py", 1, "x = 1  # see #12\n"),
            [],
        ),
        (
            "new number on an edited line",
            ("a.py", 1, "x = 2  # see #12 and #13\n"),
            ("a.py", 1, "x = 1  # see #12\n"),
            ["#13"],
        ),
        (
            "carried over in a moved comment",
            ("a.go", 3, "package a\n\n// Since #12, retried.\n"),
            ("b.py", 2, "x = 1\n# Since #12, retried.\n"),
            [],
        ),
    ]
    for name, added, removed, want in carried_cases:
        got_refs = cited(added, removed)
        if got_refs != want:
            failures.append(f"comment {name}: expected {want!r}, got {got_refs!r}")

    # changed_lines: both sides of a -U0 diff, a deleted and an added file, a
    # path with a space, and hunk lines that look like file headers.
    diff = "\n".join(
        [
            "diff --git a/a.py b/a.py",
            "--- a/a.py",
            "+++ b/a.py",
            "@@ -1,0 +2,3 @@",
            "+a",
            "+b",
            "+c",
            "@@ -9 +12 @@",
            "-old",
            "+new",
            "@@ -20,2 +23,0 @@",
            "-d",
            "-e",
            "diff --git a/b.py b/b.py",
            "deleted file mode 100644",
            "--- a/b.py",
            "+++ /dev/null",
            "@@ -1,2 +0,0 @@",
            "-f",
            "-g",
            "diff --git a/c d.py b/c d.py",
            "new file mode 100644",
            "--- /dev/null",
            "+++ b/c d.py\t",
            "@@ -0,0 +1 @@",
            "+x = 1",
            "diff --git a/m.sql b/m.sql",
            "--- a/m.sql",
            "+++ b/m.sql",
            "@@ -3 +3 @@",
            "--- an old comment",
            "+++ x",
            "@@ -7 +7,2 @@",
            "-y",
            "+y",
            "+z",
            "\\ No newline at end of file",
        ]
    )
    got_changed = changed_lines(diff)
    want_changed = (
        {"a.py": {9, 20, 21}, "b.py": {1, 2}, "m.sql": {3, 7}},
        {"a.py": {2, 3, 4, 12}, "c d.py": {1}, "m.sql": {3, 7, 8}},
    )
    if got_changed != want_changed:
        failures.append(f"changed_lines: got {got_changed!r}")

    if failures:
        print("check_pr_policy --self-test FAILED:", file=sys.stderr)
        for failure in failures:
            print(f"  {failure}", file=sys.stderr)
        return 1
    print("check_pr_policy --self-test: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
