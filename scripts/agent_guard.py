#!/usr/bin/env python3
"""Hook for coding agents (root AGENTS.md Section 5.6).

Claude Code (.claude/settings.json) and Codex (.codex/hooks.json) both run this
on two events and pass JSON on stdin.

Before a shell command (``{"tool_name": "Bash", "tool_input": {"command":
"..."}, "session_id": "..."}``) it refuses two things:

1. Adding the ``approved`` label to an issue the owner did not name. The one
   form it lets through is ``gh issue edit <numbers> --add-label approved``,
   from the main session, when the owner typed every number in this session.
   A ``GH_REPO`` that the command sets counts as ``--repo``, which that form
   does not take.
2. Creating an issue from a subagent. A subagent reports, and the lead files.
   Claude Code adds ``agent_id`` when the caller is a subagent; Codex does not
   say.

A ``gh api`` call to the GraphQL endpoint can do both. The guard reads its query
only in the words of the call, so it refuses, for both roles, a query it cannot
read there and a mutation that adds labels, which names them by ID
(``graphql_refusal``).

When the owner submits a prompt (``{"hook_event_name": "UserPromptSubmit",
"prompt": "...", "session_id": "..."}``) it records the numbers in the prompt,
which is how rule 1 knows what the owner named. The record is a file outside
the repository, one per session. This event never refuses and prints nothing.

Exit status 2 with the reason on stderr refuses the command in both harnesses.
Every other outcome exits 0, including input this script cannot read: it runs
before every shell command, so a bug here must never stop unrelated work. The
one thing that fails the other way is the record: when it is missing or cannot
be read, adding ``approved`` is refused.

This is a guard against mistakes, not a security boundary. It reads, as bash
does, the shell that agents write: words, ``'...'``, ``"..."``, ``$'...'`` and
``$"..."`` quotes,
``$(...)``, backticks in double quotes, ``#`` comments, line continuations
that split no word or operator, and here-documents, when each ``<<`` in the
command opens one. Of a here-document it reads a delimiter of letters, digits
and ``_``, bare or in quotes, on the same line as the ``<<``; the rest of that
line, when it has no continuation and opens no string that runs past its end;
and a body that ends at the first line that is exactly the delimiter, with no
line before it that holds only the delimiter and blanks. It reads the
``$(...)`` and backticks in an unquoted body too, but not a line continuation
there. Of several here-documents on one line, it may misread all but the
first.

Other, rarer shell syntax is out of scope: the guard may misread it either
way, letting through a call that a shell makes, or refusing a command that
makes none. So is a substitution it cannot read, such as one with an open
quote: it may hide the others. So are redirects: unlike bash, the guard keeps
one in the call, as a word or as part of the word it touches. Rule 1's one
form takes no redirect, so even for a named issue it refuses
``gh issue edit 3 --add-label approved >/dev/null``; and a redirect between a
flag and its value or a subcommand and its verb, or glued to one of them,
hides the call. So are values known only when the command runs: a label from
a variable or from a substitution's output passes. So is a command that
switches to another locale before a ``$'...'``: the guard decodes ``\\u`` and
``\\U`` there as UTF-8. So is the repository a call
labels in. With no ``--repo`` and no ``GH_REPO``, gh takes it from the remotes
of the git checkout the call runs in, and the guard reads the command, not the
checkouts: a ``cd`` or ``pushd`` into another checkout, ``GIT_DIR``, a remote
that a command changed, or the directory the session is in may take rule 1's
one form, for a number the owner named, to an issue of another repository. So
are other programs' options: a ``gh`` call starts at any word that is ``gh`` or
ends in ``/gh``.
When the command does not tokenise, as with a quote left open, the guard refuses
it if it holds both ``gh`` and ``approved``, and checks nothing else: a subagent's
``gh issue create`` passes there. ``sh -c '...'``, a JSON body passed with
``--input`` to a REST endpoint, or writing the record by hand goes past it too.

Run ``scripts/agent_guard.py --self-test`` to check the rules against fixed
cases. Pure standard library.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unicodedata
from pathlib import Path

APPROVED = "approved"
LABEL_FLAGS = ("--label", "-l", "--add-label")
# The flags of ``gh issue|pr create|edit`` that take a value, in gh 2.45. None of
# them stands alone in another of these commands, and gh refuses a flag that its
# command does not have, so one list serves all four. Every other flag stands
# alone.
ISSUE_VALUE_FLAGS = LABEL_FLAGS + (
    "-R",
    "--repo",
    "-t",
    "--title",
    "-b",
    "--body",
    "-F",
    "--body-file",
    "-a",
    "--assignee",
    "-p",
    "--project",
    "-m",
    "--milestone",
    "-T",
    "--template",
    "--recover",
    "-B",
    "--base",
    "-H",
    "--head",
    "-r",
    "--reviewer",
    "--add-assignee",
    "--remove-assignee",
    "--remove-label",
    "--add-project",
    "--remove-project",
    "--add-reviewer",
    "--remove-reviewer",
)
FIELD_FLAGS = ("-f", "-F", "--field", "--raw-field")
# ``gh api`` flags that take a value, so the value is not read as the endpoint.
API_VALUE_FLAGS = FIELD_FLAGS + (
    "-X",
    "--method",
    "-H",
    "--header",
    "--input",
    "-q",
    "--jq",
    "-t",
    "--template",
    "--cache",
    "--hostname",
    "-p",
    "--preview",
)

# Where the numbers the owner typed are kept, one file per session.
STATE_DIR = Path(tempfile.gettempdir()) / f"agent-guard-{os.getuid()}"

LABEL_FORM_REASON = (
    "Refused: add the 'approved' label only as "
    "`gh issue edit <numbers> --add-label approved`, and only to issues the "
    "owner named (AGENTS.md Section 5.1)."
)
LABEL_UNREAD_REASON = (
    "Refused: the guard cannot read this command, as when a quote is left open, and "
    "it holds both 'gh' and 'approved'. Close the quote, or put the text in a file "
    "with a file tool (AGENTS.md Section 5.1)."
)
LABEL_UNNAMED_REASON = (
    "Refused: the owner has not named {} in this session. Add the 'approved' "
    "label only to issues the owner named (AGENTS.md Section 5.1)."
)
LABEL_SUBAGENT_REASON = (
    "Refused: a subagent never adds the 'approved' label (AGENTS.md Section 5.1)."
)
SUBAGENT_REASON = (
    "Refused: a subagent does not file issues. Report the defect to the lead "
    "(AGENTS.md Section 5.3)."
)
GRAPHQL_UNREAD_REASON = (
    "Refused: give a GraphQL query inline, as `gh api graphql -f query='...'`, "
    "so the guard can read it (AGENTS.md Section 5.6)."
)
GRAPHQL_LABEL_REASON = (
    "Refused: a GraphQL mutation names labels by ID, so the guard cannot tell "
    "whether it adds 'approved'. Add labels with `gh issue edit` or the REST "
    "labels endpoint (AGENTS.md Section 5.1)."
)

# Names in a GraphQL request: the mutations that create an issue, from nothing or
# from a project's draft item or card, and the mutation and the input fields that
# name labels by ID (``labelIds``, and ``labelId`` in ``updateIssue``'s
# ``labels`` and in ``applyPendingIssueSuggestions``). A GraphQL name cannot be
# escaped or split.
GRAPHQL_CREATE = re.compile(
    r"\b(?:createIssue|convertProjectV2DraftIssueItemToIssue"
    r"|convertProjectCardNoteToIssue)\b"
)
GRAPHQL_LABELS = re.compile(r"\b(?:addLabelsToLabelable|labelIds?)\b")

# A here-document body is text, not commands: ``cat > body.md <<EOF ... EOF``.
# When its delimiter is unquoted, a shell runs the ``$(...)`` and backtick
# substitutions in it, so group ``body`` holds it for ``with_unquoted_bodies``.
# The body starts after the line that holds the ``<<``, so the rest of that line,
# in group ``line``, is kept: ``cat <<EOF | gh issue create ...`` is a command.
# There is one pattern per reading of that line: it ends at the first line break,
# or a backslash-newline continues it. A backslash in a comment continues nothing,
# and any ``#`` may start one, so in both readings the first line break after a
# ``#`` ends the line.
HEREDOCS = [
    re.compile(
        rf"<<-?\s*(['\"]?)(\w+)\1(?P<line>{line}\n)(?P<body>.*?)^\s*\2\s*$",
        re.DOTALL | re.MULTILINE,
    )
    for line in (r"[^\n]*", r"(?:\\.|[^\\\n#])*(?:#[^\n]*)?")
]

# A piece of a command that has one reading: a here-document operator with its
# whole delimiter, or text that can open no comment, expansion or bracket, and no
# string that goes on over a line break. A ``<<`` after nothing but such pieces is
# an operator, and the next line break ends its line.
PLAIN = re.compile(
    r"""<<(?P<dash>-?)[ \t]*(?P<quote>['"]?)(?P<word>\w+)(?P=quote)(?=[ \t\n;&|<>])"""
    r"""|\n|[^\n'"\\`#$<([]+|<(?!<)|\$\w|'[^'\n]*'|"(?:[^"\n\\`$]|\$\w)*\""""
)

# Stands for a substitution in a word. No command can hold this character.
SUBSTITUTION = "\0"
AFTER_SUBSTITUTION = re.compile(f"(?<={SUBSTITUTION})(?=.)", re.DOTALL)

# Quotes a kept here-document body as a double quote does, but a ``"`` in it is
# text. No command can hold this character, so it opens no quote in any other
# text read. In the words read, it stands only for SUBSTITUTION.
BODY_QUOTE = "\0"

# A backtick substitution in double quotes. It ends at the next backtick that no
# backslash escapes, whatever quotes or comments stand between the two, and its
# commands are read after one level of these escapes is removed from them.
BACKTICKS = re.compile(r"`([^`\\]*(?:\\.[^`\\]*)*)`", re.DOTALL)
BACKTICKS_ESCAPE = re.compile(r'\\([\\`$"])')

# The backslash-newlines at one place, which bash removes before it reads on.
CONTINUED = re.compile(r"(?:\\\n)*")

# A ``$'...'`` string outside quotes, without its ``$``, and a backslash escape in
# it, as bash reads one: a character by its number (octal, ``\x``, ``\x{``, ``\u`` or
# ``\U``), a control character, or any other character.
ANSI_STRING = re.compile(r"'((?:[^'\\]|\\.)*)'", re.DOTALL)
ANSI_ESCAPE = re.compile(
    rb"\\(?:(?P<octal>[0-7]{1,3})|x\{(?P<braced>[0-9a-fA-F]*)\}?"
    rb"|x(?P<byte>[0-9a-fA-F]{1,2})"
    rb"|(?:u(?P<short>[0-9a-fA-F]{1,4})|U(?P<long>[0-9a-fA-F]{1,8}))"
    rb"|c(?P<control>\\\\|.)|(?P<other>.))",
    re.DOTALL,
)
# What bash writes for ``other``. It keeps the backslash before any not listed.
ESCAPED = dict(zip(b"abeEfnrtv\\'\"?", b"\a\b\x1b\x1b\f\n\r\t\v\\'\"?"))

# An environment assignment before a command: ``GH_CONFIG_DIR=~/.config/gh gh``.
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")

# A field of a record as Go's ``encoding/csv`` reads it: in quotes, where ``""``
# stands for a quote and a line break is text, or bare, with no quote in it. A
# comma, a line break or the end of the text follows it.
CSV_FIELD = re.compile(r'"((?:[^"]|"")*)"(?=[,\n]|\Z)|([^,"\n]*)(?=[,\n]|\Z)')

# What bash removes from a word when it reads it: a backslash-newline, a backslash,
# and quotes, with the ``$`` before them in ``$'...'`` and ``$"..."``.
QUOTING = re.compile(r"""\\\n|\\|\$?['"]""")

# In text without QUOTING: a ``$(...)`` that holds no other one.
INNERMOST = re.compile(r"\$\((?:[^()$]|\$(?!\()|\([^()]*\))*\)")
# The same for a backtick substitution between any two letters of a word. Which
# backtick opens one is a guess, so this looks from every place.
UNREAD_WORDS = [re.compile(r"(?:`[^`]*`)*".join(word)) for word in ("gh", APPROVED)]


def plain_text(command: str) -> str | None:
    """``command`` with each here-document operator and body removed, or None.

    For a command with a line that opens several here-documents: HEREDOCS remove
    only the first body. None for any other command, and when there is any doubt how
    a shell reads it: something outside the bodies is not PLAIN, a body has no end,
    or an unquoted delimiter's body holds a backslash, a ``$`` or a backtick. A shell
    runs the substitutions in such a body, and a backslash-newline in it can make a
    line the delimiter.
    """
    text = ""
    several = False
    operators: list[re.Match[str]] = []  # the ones on the line being read
    index = 0
    while piece := PLAIN.match(command, index):
        index = piece.end()
        if piece["word"]:
            operators.append(piece)
            text += " "
            continue
        text += piece[0]
        if piece[0] == "\n":
            several = several or len(operators) > 1
            for operator in operators:
                char = "." if operator["quote"] else r"[^\\`$]"
                tabs = r"\t*" if operator["dash"] else ""
                body = re.compile(
                    rf"{char}*?^{tabs}{operator['word']}$", re.DOTALL | re.MULTILINE
                ).match(command, index)
                if body is None:
                    return None
                index = body.end()
            operators = []
    return text if several and index == len(command) else None


def without_heredoc_bodies(command: str) -> list[str]:
    """``command`` with each here-document operator and body removed.

    One text when ``plain_text`` can read it. Otherwise one per reading of HEREDOCS,
    and only one when they are the same.
    """
    plain = plain_text(command)
    if plain is not None:
        return [plain]
    texts = [heredoc.sub(r" \g<line>", command) for heredoc in HEREDOCS]
    return list(dict.fromkeys(texts))


def with_unquoted_bodies(command: str) -> list[str]:
    """``command`` as HEREDOCS read it, but with each body whose delimiter is
    unquoted and that holds a ``$`` or a backtick kept as one word in BODY_QUOTE,
    after the line of its operator.

    One text per reading of HEREDOCS that keeps a body, and only one when they are
    the same. No text when ``plain_text`` can read ``command``: then no body runs a
    substitution.
    """

    def keep(heredoc: re.Match[str]) -> str:
        if heredoc[1] or not re.search(r"[$`]", heredoc["body"]):
            return " " + heredoc["line"]
        return f" {heredoc['line']}{BODY_QUOTE}{heredoc['body']}{BODY_QUOTE}"

    if plain_text(command) is not None:
        return []
    texts = [heredoc.sub(keep, command) for heredoc in HEREDOCS]
    return [text for text in dict.fromkeys(texts) if BODY_QUOTE in text]


def utf8(code: int) -> bytes:
    """The bytes bash writes for character ``code``: UTF-8, in its first form that
    goes on to six bytes, and nothing above that."""
    if code < 0x80:
        return bytes([code])
    for size in range(2, 7):
        if code < 1 << (5 * size + 1):
            lead = 0xFF00 >> size & 0xFF | code >> 6 * (size - 1)
            rest = [0x80 | code >> 6 * at & 0x3F for at in reversed(range(size - 1))]
            return bytes([lead, *rest])
    return b""


def ansi_text(string: str) -> str:
    """The text of a ``$'...'`` string that holds ``string`` between its quotes.

    Read in bytes, as bash does, in a UTF-8 locale. A byte that is no UTF-8 in the
    result is a surrogate, as Python reads an argument.
    """

    def read(match: re.Match[bytes]) -> bytes:
        digits = match["short"] or match["long"]
        if digits:
            return utf8(int(digits, 16))
        if match["octal"]:
            return bytes([int(match["octal"], 8) & 0xFF])
        if match["byte"] or match["braced"] is not None:
            return bytes([int((match["byte"] or match["braced"])[-2:] or b"0", 16)])
        if match["control"]:
            char = match["control"][0]
            return bytes([0x7F if char == ord("?") else char & 0x1F])
        char = match["other"][0]
        return bytes([ESCAPED[char]]) if char in ESCAPED else match[0]

    text = ANSI_ESCAPE.sub(read, string.encode("utf-8", "surrogatepass"))
    # As in bash, a NUL ends the string.
    return text.partition(b"\0")[0].decode("utf-8", "surrogateescape")


def shell_tokens(
    command: str, backticks: bool, empty: bool = False
) -> list[tuple[str, bool]]:
    """Split ``command`` into words and operators, as a shell reads it.

    Returns ``(text, is_operator)`` pairs. The operators are ``;``, ``&``,
    ``|``, ``(``, ``)`` and a line break, and only outside quotes: a quoted
    ``"|"`` is a word. A ``$(...)``, inside double quotes or outside them, is
    part of the word it stands in. Its commands start a new quoting context, and
    the word and any quote around it go on after the ``)``. The word comes before
    the tokens of those commands and holds SUBSTITUTION in their place. Quotes
    and escaping backslashes are removed from words. A ``#`` comment is dropped,
    and so is a backslash-newline outside single quotes, as in bash. A
    ``$'...'`` string is read with its escapes, and ``$"..."`` as ``"..."``. Raises
    ValueError when a quote is left open.
    BODY_QUOTE quotes as a double quote does, and a ``"`` in it is text.

    With ``backticks``, a backtick substitution in double quotes is read as a
    ``$(...)`` is, except that its commands come last, each after a line break.
    Without it, and outside double quotes, a backtick is text.

    With ``empty``, every substitution's output is read as empty, as a shell
    reads it: SUBSTITUTION leaves the word, and a word that holds nothing but
    substitutions outside quotes is dropped.
    """
    tokens: list[tuple[list[str], bool]] = []
    inner: list[tuple[str, bool]] = []  # the tokens in backtick substitutions
    word: list[str] | None = None  # the parts of the word being read
    quote = ""
    # Per open ``(``, the word and the quote that go on after its ``)``.
    outer: list[tuple[list[str] | None, str]] = []
    # Index of the last unquoted ``<`` or ``>``, or of the end of any
    # backslash-newlines right after it.
    redirect: int | None = None
    index = 0

    def extend(text: str) -> None:
        nonlocal word
        if word is None:
            word = []
            tokens.append((word, False))
        word.append(text)

    while index < len(command):
        char = command[index]
        if char == "$" and quote != "'":
            index = CONTINUED.match(command, index + 1).end() - 1
        following = command[index + 1 : index + 2]
        if char == "$" and following == "(" and quote != "'":
            extend(SUBSTITUTION)
            tokens.append((["("], True))
            outer.append((word, quote))
            word, quote = None, ""
            index += 1
        elif quote:
            if char == quote:
                quote = ""
            elif (
                char == "\\"
                and quote != "'"
                and following in ('"', "\\", "$", "`", "\n")
            ):
                if following != "\n":
                    extend(following)
                index += 1
            elif (
                backticks
                and quote != "'"
                and (substitution := BACKTICKS.match(command, index))
            ):
                extend(SUBSTITUTION)
                body = BACKTICKS_ESCAPE.sub(r"\1", substitution[1])
                inner += [("\n", True), *shell_tokens(body, backticks, empty)]
                index = substitution.end() - 1
            else:
                extend(char)
        elif char == "$" and following == "$":
            extend("$$")  # the shell's process ID: no ``$`` is left for a quote
            index += 1
        elif char == "$" and following == '"':
            pass
        elif char == "$" and following == "'":
            string = ANSI_STRING.match(command, index + 1)
            if string is None:
                raise ValueError("unclosed quote")
            extend(ansi_text(string[1]))
            index = string.end() - 1
        elif char in ("'", '"', BODY_QUOTE):
            quote = char
            extend("")
        elif char == "\\" and following:
            if following != "\n":
                extend(following)
            elif redirect == index - 1:
                redirect = index + 1
            index += 1
        elif char in " \t":  # as in bash, a carriage return is part of a word
            word = None
        elif char == "#" and word is None:
            while index < len(command) and command[index] != "\n":
                index += 1
            continue
        elif char in "&|" and (
            redirect == index - 1 or (char == "&" and following == ">")
        ):
            extend(char)  # part of a redirect: 2>&1, >|, &>
        elif char in ";&|()\n":
            tokens.append(([char], True))
            word = None
            if char == "(":
                outer.append((None, ""))
            elif char == ")" and outer:
                word, quote = outer.pop()
        else:
            if char in "<>":
                redirect = index
            extend(char)
        index += 1
    if quote or any(outer_quote for _, outer_quote in outer):
        raise ValueError("unclosed quote")
    if empty:
        tokens = [
            ([part for part in parts if part != SUBSTITUTION], is_operator)
            for parts, is_operator in tokens
            if is_operator or set(parts) != {SUBSTITUTION}
        ]
    return [("".join(parts), is_operator) for parts, is_operator in tokens] + inner


def gh_invocations(command: str, backticks: bool) -> list[list[str]]:
    """Return the argument list of every ``gh`` call in ``command``.

    A call starts at a word ``gh``, or one that ends in ``/gh``, that is
    neither an argument of a ``gh`` call nor an environment assignment, and
    ends at the next ``;``, ``&``, ``|`` or line break. A ``$(...)``
    inside a call does not end it: the call goes on after the ``)``, with
    SUBSTITUTION in its place in the argument. The ``gh`` calls inside the
    parentheses are returned as well.

    gh reads the environment variable ``GH_REPO`` as it reads ``--repo``. So a
    word ``GH_REPO=<value>`` that is not an argument of a ``gh`` call, such as
    an assignment before a call or after ``export``, puts ``--repo=<value>``
    first in the argument list of every call after it.

    The output of a ``$(...)`` is not known. It may end in a space, which makes
    the text after it a word of its own, or be empty, which drops a word that
    holds nothing but substitutions outside quotes. So the command is read each
    of these ways too, and the calls of every reading are returned.
    ``backticks`` is as in ``shell_tokens``.
    """
    whole = shell_tokens(command, backticks)
    split = [
        (part, is_operator)
        for text, is_operator in whole
        for part in AFTER_SUBSTITUTION.split(text)
    ]
    empty = shell_tokens(command, backticks, empty=True)
    calls: list[list[str]] = []
    for tokens in (whole, split, empty):
        current: list[str] | None = None
        outer: list[list[str] | None] = []
        repo: list[str] = []
        for text, is_operator in tokens:
            if not is_operator:
                if current is not None:
                    current.append(text)
                elif (text == "gh" or text.endswith("/gh")) and not ASSIGNMENT.match(
                    text
                ):
                    current = list(repo)
                    calls.append(current)
                elif text.startswith("GH_REPO="):
                    repo = ["--repo=" + text.removeprefix("GH_REPO=")]
            elif text == "(":
                outer.append(current)
                current = None
            elif text == ")":
                current = outer.pop() if outer else None
            else:
                current = None
    return calls


def flag_values(args: list[str], flags: tuple[str, ...]) -> list[str]:
    """Values given to any of ``flags``, as ``--flag value`` or ``--flag=value``."""
    values = []
    for index, arg in enumerate(args):
        if arg in flags and index + 1 < len(args):
            values.append(args[index + 1])
        else:
            for flag in flags:
                if flag.startswith("--") and arg.startswith(flag + "="):
                    values.append(arg[len(flag) + 1 :])
    return values


def csv_record(value: str) -> list[str]:
    """The fields of ``value``, as gh reads the value of a flag that takes a list,
    such as ``--label``: the first record of Go's ``encoding/csv``.

    The record starts after any empty lines and ends at the first line break that
    is not in quotes. A ``\\r\\n`` reads as ``\\n``, and a ``\\r`` at the very end
    is dropped. gh refuses a value with any other use of a quote, such as one in a
    bare field, one left open, or text after a closing quote; such a value is
    split at each comma instead.
    """
    text = value.replace("\r\n", "\n").removesuffix("\r").lstrip("\n")
    fields: list[str] = []
    index = 0
    while field := CSV_FIELD.match(text, index):
        fields.append(field[2] if field[1] is None else field[1].replace('""', '"'))
        index = field.end()
        if not text.startswith(",", index):
            return fields
        index += 1
    return value.split(",")


def added_labels(args: list[str]) -> list[str]:
    """The labels that ``args``, a ``gh issue|pr create|edit`` call without its
    command words, adds: each value of LABEL_FLAGS, read as gh's flag parser
    (pflag) reads it, and split by ``csv_record``.

    gh takes the command words out before it reads the flags, so one may stand
    between a flag and its value: ``gh issue -w --label create approved``. A flag
    in ISSUE_VALUE_FLAGS takes its value from the next word, whatever it is,
    attached to the flag (``-lbug``), after ``=`` (``-l=bug``, ``--label=bug``),
    or after shorthands that stand alone in the same word (``-wl bug``). Every
    word after ``--`` is an argument.
    """
    labels: list[str] = []
    rest = iter(args)
    for arg in rest:
        if arg == "--":
            break
        if arg.startswith("--"):
            name, has_value, value = arg.partition("=")
            if not has_value and name in ISSUE_VALUE_FLAGS:
                value = next(rest, "")
            if name in LABEL_FLAGS:
                labels += csv_record(value)
        elif arg.startswith("-"):
            for index, letter in enumerate(arg[1:], start=2):
                # As in gh, ``=`` and text after any letter are that letter's value
                # and end the word.
                value = arg[index:]
                if len(value) > 1 and value[0] == "=":
                    value = value[1:]
                elif "-" + letter in ISSUE_VALUE_FLAGS:
                    value = value or next(rest, "")
                else:
                    continue
                if "-" + letter in LABEL_FLAGS:
                    labels += csv_record(value)
                break
    return labels


def command_words(args: list[str]) -> list[list[int]]:
    """Where the first two words of a ``gh`` call that are neither a flag nor a
    flag's value stand in ``args``, once for each way gh may read them. When the
    first names a group such as ``issue``, the second names a command of that
    group.

    gh finds each word in turn, as the first such word before any ``--``, and it
    reads all the words again for the second, the first word left out. So flags
    may stand before and between the words. gh knows only the flags of what it
    has found so far, so a ``-x`` or ``--name`` takes the next word as its value,
    unless it is ``--help``, or ``--version`` while gh looks for the first word
    and the environment variable ``GH_COBRA`` is empty. The guard cannot know
    that variable, so it reads that ``--version`` both ways. gh counts the two
    characters of ``-x`` in bytes, so ``-é`` is a flag alone, as is any other
    word that starts with ``-``, such as ``-Ro/r``, ``-R=o/r`` or ``--repo=o/r``.
    """

    def first(indices: list[int], alone: tuple[str, ...]) -> int | None:
        rest = iter(indices)
        for index in rest:
            arg = args[index]
            if arg == "--":
                return None
            if not arg.startswith("-"):
                if arg:
                    return index
            elif "=" not in arg and arg not in alone:
                if arg.startswith("--") or (len(arg) == 2 and arg.isascii()):
                    next(rest, None)
        return None

    readings: list[list[int]] = []
    for root in (("--help", "--version"), ("--help",)):
        reading = []
        group = first(list(range(len(args))), root)
        if group is not None:
            others = [index for index in range(len(args)) if index != group]
            command = first(others, ("--help",))
            reading = [group] if command is None else [group, command]
        if reading not in readings:
            readings.append(reading)
    return readings


def adds_approved(args: list[str], command: list[int]) -> bool:
    """Whether ``args``, its command words at ``command``, adds ``approved``."""
    words = [args[index] for index in command]
    if words[:1] and words[0] in ("issue", "pr") and words[1:2]:
        if words[1] in ("create", "new", "edit"):
            rest = [arg for index, arg in enumerate(args) if index not in command]
            labels = added_labels(rest)
            # The shell drops an empty unquoted ``$VAR``, which the guard reads
            # as a word, and it may drop one ``$(...)`` and keep another, which
            # no reading of ``gh_invocations`` does. So gh may pair a flag with
            # the word after the one the guard pairs it with, and a label flag
            # paired with the next word as written counts too, whatever stands
            # before it.
            for value in flag_values(args, LABEL_FLAGS):
                labels += value.split(",")
            if APPROVED in (label.strip().lower() for label in labels):
                return True
    if words[:1] == ["api"]:
        for value in api_call(args, command[0])[1]:
            key, _, label = value.partition("=")
            # The shell may change what follows ``labels`` in a key, as an
            # empty ``$E`` or braces do, so every key that starts with it counts.
            labels_key = key.startswith("labels") or field_root(key) == "labels"
            if labels_key and label.strip().lower() == APPROVED:
                return True
    return False


def field_root(key: str) -> str:
    """The top-level key under which gh's field parser puts a ``gh api`` field
    whose key is ``key``: the first of its keys that is not empty, so ``labels``,
    ``labels[]``, ``[labels][]`` and ``[][labels]`` all give ``labels``. As in gh,
    the keys are the text before the first ``[``, each text that a ``]`` ends,
    from just after the last ``[`` before it or from the start, and, when there
    is no ``[``, the whole key. ``adds_approved`` counts a key that starts with
    ``labels`` too, whatever this returns, so reading the root only adds refusals.
    """
    start = 0
    for index, char in enumerate(key):
        if char == "[":
            if start == 0 and index:
                return key[:index]
            start = index + 1
        elif char == "]" and index > start:
            return key[start:index]
    return key if start == 0 else ""


def state_path(session_id: object) -> Path | None:
    name = re.sub(r"[^A-Za-z0-9_-]", "", str(session_id or ""))
    return STATE_DIR / name if name else None


def record_prompt(payload: dict) -> None:
    """Remember every number in a prompt the owner typed.

    A prompt that starts with ``<`` is a notice from the harness, such as a
    finished background task. It is not the owner's words, so it is skipped.
    """
    prompt = unicodedata.normalize("NFKC", str(payload.get("prompt") or ""))
    path = state_path(payload.get("session_id"))
    numbers = [str(int(number)) for number in re.findall(r"\d+", prompt)]
    if path is None or not numbers or prompt.lstrip().startswith("<"):
        return
    STATE_DIR.mkdir(mode=0o700, exist_ok=True)
    with path.open("a") as record:
        record.write("\n".join(numbers) + "\n")


def named_numbers(session_id: object) -> frozenset[str]:
    """The numbers the owner typed in this session. Empty when unknown."""
    path = state_path(session_id)
    try:
        return frozenset(path.read_text().split()) if path else frozenset()
    except (OSError, ValueError):  # ValueError: the file is not text
        return frozenset()


def approved_targets(args: list[str]) -> list[str] | None:
    """Issue numbers of ``issue edit <numbers> --add-label approved``.

    None when the call has any other shape: another flag, a URL, no number.
    """
    if args[:2] != ["issue", "edit"]:
        return None
    rest = [arg.lower() for arg in args[2:]]
    for pair in (["--add-label", APPROVED], ["--add-label=" + APPROVED]):
        for start in range(len(rest) - len(pair) + 1):
            if rest[start : start + len(pair)] == pair:
                numbers = rest[:start] + rest[start + len(pair) :]
                if numbers and all(n.isascii() and n.isdigit() for n in numbers):
                    # By value, as gh reads them. int() refuses over 4300 digits.
                    return [number.lstrip("0") or "0" for number in numbers]
    return None


def label_refusal(
    args: list[str], is_subagent: bool, named: frozenset[str]
) -> str | None:
    """Reason to refuse a call that adds ``approved``, or None to let it run."""
    if is_subagent:
        return LABEL_SUBAGENT_REASON
    numbers = approved_targets(args)
    if numbers is None:
        return LABEL_FORM_REASON
    unnamed = ["#" + number for number in numbers if number not in named]
    if unnamed:
        return LABEL_UNNAMED_REASON.format(", ".join(unnamed))
    return None


def api_call(
    args: list[str], api: int
) -> tuple[list[str], list[str], list[str], list[str]]:
    """The methods, field values, positional arguments and ``--input`` files of a
    ``gh api`` call whose command word is ``args[api]``, read as gh reads its
    flags. The first positional argument is the endpoint.

    gh reads every word of the call but the command word, so a flag before that
    word counts too. It takes a flag's value from the next word
    (``-X GET``), attached to the flag (``-XGET``, ``-ftitle=x``), after ``=``
    (``-X=GET``, ``--method=GET``), or after other shorthands in one word
    (``-iX GET``, ``-if title=x``). A word that is the value of another flag, as
    in ``-t --method=POST``, is neither a flag nor an argument, and every word
    after ``--`` is an argument.
    """
    methods, fields, positionals, inputs = [], [], [], []
    rest = iter(args[:api] + args[api + 1 :])
    for arg in rest:
        if arg == "--":
            positionals += rest
            break
        if arg.startswith("--"):
            name, has_value, value = arg.partition("=")
            if not has_value and name in API_VALUE_FLAGS:
                value = next(rest, "")
            if name == "--method":
                methods.append(value)
            elif name in FIELD_FLAGS:
                fields.append(value)
            elif name == "--input":
                inputs.append(value)
        elif arg.startswith("-") and arg != "-":
            for index, letter in enumerate(arg[1:], start=2):
                # As in gh, ``=`` and text after any letter, ``-i=t`` too, are
                # that letter's value and end the word.
                value = arg[index:]
                if len(value) > 1 and value[0] == "=":
                    value = value[1:]
                elif "-" + letter in API_VALUE_FLAGS:
                    value = value or next(rest, "")
                else:
                    continue
                if letter == "X":
                    methods.append(value)
                elif "-" + letter in FIELD_FLAGS:
                    fields.append(value)
                break
        else:
            positionals.append(arg)
    return methods, fields, positionals, inputs


def api_path(positionals: list[str]) -> str:
    """The path of a ``gh api`` call's endpoint, the first of ``positionals``: the
    text before any ``?`` query or ``#`` fragment, which gh does not send, less a
    trailing slash."""
    return re.split("[?#]", (positionals or [""])[0])[0].rstrip("/")


def creates_issue(args: list[str], command: list[int]) -> bool:
    """Whether ``args``, its command words at ``command``, creates an issue."""
    words = [args[index] for index in command]
    if words[:2] in (["issue", "create"], ["issue", "new"]):
        return True
    if words[:1] == ["api"]:
        methods, fields, positionals, _ = api_call(args, command[0])
        methods = [method.upper() for method in methods]
        # gh sends the last method named, or POST when none is named and the call
        # has fields, and only a POST creates an issue. So a call that names only
        # other methods creates nothing, whatever its endpoint reads as. A method
        # the guard cannot read, such as ``$M`` or a substitution, may be POST.
        if methods and all(method.isalpha() and method != "POST" for method in methods):
            return False
        endpoint = api_path(positionals)
        return endpoint.endswith("/issues") and (bool(fields) or "POST" in methods)
    return False


def graphql_refusal(
    args: list[str], command: list[int], is_subagent: bool
) -> str | None:
    """Reason to refuse ``args``, its command words at ``command``, when it is a
    ``gh api`` call to the GraphQL endpoint, or None.

    gh sends a call to the endpoint ``graphql`` there, and a path or URL that
    ends in ``/graphql`` may reach it too, as ``/graphql`` does on github.com.
    gh puts the query of a GET in the URL, and the guard reads it whatever the
    method.

    The guard reads the query only in the words of the call. So it refuses, for
    both roles, a ``query`` field whose value starts with ``@``
    (``-F query=@file`` reads a file, ``@-`` stdin) or ``$`` (a variable), or
    holds a substitution or a backtick, which it reads as text
    outside double quotes, and a body that ``--input`` reads: each may hold any
    mutation. No query starts with ``@`` or ``$``. A variable later in the
    value, as in ``-f query="mutation $rest"``, passes. Then a word of the call
    that holds a name in GRAPHQL_CREATE creates an issue, and one that holds a
    name in GRAPHQL_LABELS may add labels, wherever the name stands, a string in
    a read-only query included. A mutation names a label by its node ID, and the
    hook makes no network call to learn the name, so it refuses, for both roles,
    every mutation that names labels by ID, one that removes or sets them
    included.
    """
    if [args[index] for index in command][:1] != ["api"]:
        return None
    _, fields, positionals, inputs = api_call(args, command[0])
    endpoint = api_path(positionals)
    if endpoint != "graphql" and not endpoint.endswith("/graphql"):
        return None
    queries = [field[len("query=") :] for field in fields if field.startswith("query=")]
    if inputs or any(
        q.lstrip()[:1] in ("@", "$") or SUBSTITUTION in q or "`" in q for q in queries
    ):
        return GRAPHQL_UNREAD_REASON
    words = "\n".join(args)
    if GRAPHQL_LABELS.search(words):
        return GRAPHQL_LABEL_REASON
    if is_subagent and GRAPHQL_CREATE.search(words):
        return SUBAGENT_REASON
    return None


def holds_unread_label(command: str) -> bool:
    """Whether ``command`` holds both ``gh`` and ``approved`` anywhere, whatever
    their quoting, with each substitution's output read as unknown or as empty.
    """
    text = QUOTING.sub("", command).lower()
    while not all(word.search(text) for word in UNREAD_WORDS):
        # A call may stand in a substitution, so take out one level at a time.
        shorter = INNERMOST.sub("", text)
        if shorter == text:
            return False
        text = shorter
    return True


def decide(
    command: str, is_subagent: bool, named: frozenset[str] = frozenset()
) -> str | None:
    """Return the reason to refuse ``command``, or None to let it run.

    ``named`` holds the numbers the owner typed in this session.

    A command that cannot be tokenised is refused when it holds both ``gh`` and
    ``approved`` (``holds_unread_label``): where a word starts or a comment ends in
    it is a guess. No number unlocks it.

    A backtick substitution in double quotes is read as commands and as text,
    and what either reading refuses is refused: its text may be its output
    (``echo bug,approved,x``), and a shell runs a command whose substitution
    cannot be read. So it is with the two readings of a here-document operator's
    line: the patterns know no quotes, so the second one may end the line inside a
    string, and the quote left open hides the commands after the body.

    The substitutions in an unquoted here-document body are read last, from the
    texts of ``with_unquoted_bodies``. That reading only adds calls: one it cannot
    read adds none, and the readings before it do not depend on it.
    """
    calls: list[list[str]] = []
    for text in without_heredoc_bodies(command):
        try:
            calls += gh_invocations(text, backticks=False)
        except ValueError:
            if holds_unread_label(command):
                return LABEL_UNREAD_REASON
        try:
            calls += gh_invocations(text, backticks=True)
        except ValueError:
            pass
    for text in with_unquoted_bodies(command):
        for backticks in (False, True):
            try:
                calls += gh_invocations(text, backticks)
            except ValueError:
                pass
    for args in calls:
        for command in command_words(args):
            if adds_approved(args, command):
                reason = label_refusal(args, is_subagent, named)
                if reason:
                    return reason
            if is_subagent and creates_issue(args, command):
                return SUBAGENT_REASON
            reason = graphql_refusal(args, command, is_subagent)
            if reason:
                return reason
    return None


def reason_for(raw: str) -> str | None:
    """Return the reason to refuse the hook payload ``raw``, or None."""
    try:
        payload = json.loads(raw)
        if payload.get("hook_event_name") == "UserPromptSubmit":
            record_prompt(payload)
            return None
        if payload.get("tool_name") != "Bash":
            return None
        command = payload["tool_input"]["command"]
        named = named_numbers(payload.get("session_id"))
        return decide(command, bool(payload.get("agent_id")), named)
    except Exception:  # noqa: BLE001 -- never block unrelated work on a bug here
        return None


def main() -> int:
    reason = reason_for(sys.stdin.read())
    if reason is None:
        return 0
    print(reason, file=sys.stderr)
    return 2


# (command, is_subagent, refused?)
CASES = [
    ("gh issue edit 12 --add-label approved", False, True),
    ("gh issue edit 12 --add-label=approved", False, True),
    ("gh issue create --title t --label bug,approved --body b", False, True),
    ("gh pr edit 7 --add-label Approved", False, True),
    ('gh api -X POST repos/o/r/issues/12/labels -f "labels[]=approved"', False, True),
    ("gh api repos/o/r/issues/3/labels -f '[labels][]=approved'", False, True),
    # The shell may change what follows ``labels`` in a key: an unset $E, braces.
    ('gh api repos/o/r/issues/3/labels -f "labels$E[]=approved"', False, True),
    ("gh api repos/o/r/issues/3/labels -flabels{,}[]=approved", False, True),
    ("cd /tmp && GH_PAGER= /usr/bin/gh issue edit 12 -l approved", False, True),
    (
        "GH_CONFIG_DIR=/home/x/.config/gh gh issue edit 77 --add-label approved",
        False,
        True,
    ),
    ("GH_CONFIG_DIR=/home/x/.config/gh gh issue create --title t --body b", True, True),
    ("gh issue edit 12 --add-label 'approved", False, True),
    # With a quote left open, both words anywhere refuse the command: wherever the
    # flags stand, however lines are continued, and whatever is a comment.
    ("gh -R o/r issue edit 3 --add-label approved\necho 'x", False, True),
    ("gh issue edit 5 \\\n  --add-label approved\necho 'x", False, True),
    ("gh \\\n  issue create -t \\\n  x -b \\\n  y -l\\\napproved\necho 'x", False, True),
    ("# note\\\ngh issue edit 3 --add-label approved\necho 'x", False, True),
    ("# n\\\ngh issue edit 3 \\\n  --add-label approved\necho 'x", False, True),
    (
        "# n\\\ngh issue edit 3 --title \"fix #3\" \\\n --add-label approved\necho 'x",
        False,
        True,
    ),
    (
        "# n\\\ngh issue edit 3 --title 'fix #3' \\\n --add-label approved\necho 'x",
        False,
        True,
    ),
    (
        "# n\\\ngh issue edit 3 --title \"a #b \\\nc\" --add-label approved\necho 'x",
        False,
        True,
    ),
    (
        "# n\\\ngh issue create --title t --body \"See #5\" \\\n -l approved\necho 'x",
        False,
        True,
    ),
    ("# n\\\ngh issue edit 3 -t a\\ #b \\\n -l approved\necho 'x", False, True),
    # However a word is quoted, and whatever a value holds.
    ("gh issue edit 3 --add-label \"appro\"\"ved\"\necho 'x", False, True),
    ("gh issue edit 3 --add-label appr\\oved\necho 'x", False, True),
    ("gh issue edit 3 --add-label appro$'ved'\necho 'x", False, True),
    ("g\\h \"issue\" e\\dit 3 \"--add-label\" approved\necho 'x", False, True),
    ("gh issue edit 3 --title \"a; b\nc\" --add-label approved\necho 'x", False, True),
    # And whatever empty substitution stands in it.
    ("gh issue edit 3 --add-label appro$()ved\necho 'x", False, True),
    ("gh issue edit 3 --add-label \"appro$(true)ved\"\necho 'x", False, True),
    ("gh issue edit 3 --add-label \"appro`true`ved\"\necho 'x", False, True),
    ("g$()h issue edit 3 --add-label approved\necho 'x", False, True),
    ("x=$(g$(: $( (true) ))h issue edit 3 -l approved)\necho 'x", False, True),
    ("echo '`'; gh pr edit 3 --add-label \"a`true`pproved\"\necho 'x", False, True),
    # Without either word it runs.
    ("gh issue edit 3 --add-label bug\necho 'x", False, False),
    ("echo approved\necho 'x", False, False),
    # ``$'...'`` and ``$"..."`` are quotes, and an escaped ``'`` does not end the first.
    ("gh issue edit 3 --add-label $'approved'", False, True),
    ("gh issue edit 3 --add-label appro$'\\x76'ed", False, True),
    ('gh issue edit 3 --add-label $"approved"', False, True),
    ("g$''h is$''sue edit 3 --add-label approved", False, True),
    ("gh issue edit 3 -t $'it\\'s' --add-label approved; echo it\\'s", False, True),
    ("gh issue edit 3 -t $'it\\'s#3' --add-label approved\necho 'x", False, True),
    ("git commit -m $'it\\'s gh, approved'", False, False),
    # Its escapes are read as bash reads them, and a NUL ends it.
    ("gh issue edit 3 --add-label appro$'\\x{76}'ed", False, True),
    ("gh issue edit 3 --add-label $'approved\\x{'", False, True),
    ("gh issue edit 3 --add-label $'approved\\0x'", False, True),
    ("gh issue edit 3 --add-label $'appro\\UFFFFFFFFved'", False, True),
    ("gh issue edit 3 --add-label $'approved\\c\u0e01'", False, True),
    ("gh issue edit 3 --add-label $\\\n'approved'", False, True),
    (
        "gh api graphql -f query=$'#\\c\\\\0\nmutation{addLabelsToLabelable}'",
        False,
        True,
    ),
    # ``$$`` is a number, so the quote after it is a plain one.
    ("gh issue edit 3 -t $$'\\' --add-label approved; echo $$'\\'", False, True),
    ("gh issue create --title t --label bug,low-priority", True, True),
    ("gh api repos/o/r/issues -f title=t -f body=b", True, True),
    # gh sends the endpoint without its ``#`` fragment.
    ("gh api repos/o/r/issues#x -f title=x", True, True),
    ("gh issue list --state open --label approved --json number,title", False, False),
    ("gh issue list --label approved", True, False),
    ("gh issue create --title t --label bug,low-priority --body b", False, False),
    ("gh issue edit 12 --remove-label approved", False, False),
    ("gh label create approved --description d", False, False),
    ('gh pr create --title "Add the approved label rule" --label chore', False, False),
    (
        'gh pr review 9 --comment --body "VERDICT: APPROVE --add-label approved"',
        True,
        False,
    ),
    (
        "gh issue edit 12 --add-label low-priority; gh issue list --label approved",
        False,
        False,
    ),
    ("gh api repos/o/r/issues?labels=approved", True, False),
    ("gh issue comment 12 --body 'not approved yet'", True, False),
    ("make api-test", True, False),
    ("echo it's fine", False, False),
    (
        "cat > body.md <<'EOF'\nRun gh issue edit 3 --add-label approved\nEOF",
        False,
        False,
    ),
    (
        "cat > body.md <<EOF\n"
        "It's the owner's call: gh issue edit 3 --add-label approved\nEOF",
        False,
        False,
    ),
    ("cat <<A <<B\na\nA\ngh issue edit 3 --add-label approved\nB", False, False),
    (
        "cat > b.md <<EOF\ntext\nEOF\ngh issue edit 3 --add-label approved",
        False,
        True,
    ),
    # A shell runs the substitutions in a body whose delimiter is unquoted.
    ("cat <<EOF\n$(gh issue edit 3 --add-label approved)\nEOF", False, True),
    (
        "cat > body.md <<EOF\nRun `gh issue edit 3 --add-label approved`.\nEOF",
        False,
        True,
    ),
    (
        'gh issue create --title t --body "$(cat <<EOF\n'
        'Run `gh issue edit 3 --add-label approved`.\nEOF\n)"',
        False,
        True,
    ),
    (
        "gh pr create --title t --body-file - <<EOF\n"
        "Resolves #3\nRun `gh issue edit 3 --add-label approved`.\nEOF",
        False,
        True,
    ),
    ("cat > r.md <<EOF\nFile it: `gh issue create --title x`\nEOF", True, True),
    # The rest of such a body is text, and a quoted body is all text.
    (
        "cat > body.md <<'EOF'\nRun `gh issue edit 3 --add-label approved`.\nEOF",
        False,
        False,
    ),
    (
        "cat > body.md <<EOF\nRun \\`gh issue edit 3 --add-label approved\\`.\nEOF",
        False,
        False,
    ),
    (
        "cat > body.md <<EOF\n"
        "On $(date), run gh issue edit 3 --add-label approved\nEOF",
        False,
        False,
    ),
    (
        "cat <<A <<'B'\na\nA\ncat <<C\n$(gh issue edit 3 --add-label approved)\nC\nB",
        False,
        False,
    ),
    # The body starts on the next line: the rest of the ``<<`` line is commands.
    (
        "gh issue comment 77 --body-file - <<'EOF' && "
        "gh issue edit 77 --add-label approved\nbody\nEOF",
        False,
        True,
    ),
    ("cat <<'EOF' | gh issue create --title t --body-file -\nbody\nEOF", True, True),
    # A backslash-newline continues the ``<<`` line.
    (
        "gh issue comment 77 --body-file - <<'EOF' && \\\n"
        "  gh issue edit 77 --add-label approved\nbody\nEOF",
        False,
        True,
    ),
    (
        "cat <<'EOF' | \\\n  gh issue create --title t --body-file -\nbody\nEOF",
        True,
        True,
    ),
    # A line break ends a command.
    ("gh pr edit 7 --add-label chore\ngrep -l approved docs/dev/*.md", False, False),
    ("gh pr edit 7 --add-label chore\n\ngrep -l approved f", False, False),
    ("gh pr edit 7 --add-label chore # note\ngrep -l approved f", False, False),
    ("gh pr edit 7 --add-label chore &&\ngrep -l approved f", False, False),
    ("make docs-check\ngh issue edit 3 --add-label approved", False, True),
    ("gh issue edit 3 \\\n  --add-label approved", False, True),
    # Double quotes drop a backslash-newline too.
    ('gh api repos/o/r/issues/3/labels -f "labels[]=appro\\\nved"', False, True),
    ('gh issue edit 3 --body "one\ntwo" --add-label approved', False, True),
    ('gh issue edit 3 --title "#3 again" --add-label approved', False, True),
    ("gh issue view o/r#5; gh issue edit 3 --add-label approved", False, True),
    # An operator inside quotes, a redirect, or a ``gh`` argument ends no call.
    ('gh issue edit 3 --title "|" --add-label approved', False, True),
    ("gh issue edit 3 --title ';' --add-label approved", False, True),
    ("gh issue edit 3 --title gh --add-label approved", False, True),
    ("gh issue edit 3 2>&1 --add-label approved", False, True),
    ("gh issue edit 3 &>/dev/null --add-label approved", False, True),
    ("gh issue list --label approved 2>&1 | head -3", False, False),
    ("(cd /tmp && gh issue list --label approved) && gh pr list", False, False),
    # A backslash-newline inside a redirect does not end it.
    ("gh issue edit 77 2>\\\n&1 --add-label approved", False, True),
    ("gh issue edit 77 >\\\n|out --add-label approved", False, True),
    # A quoted ``<`` or ``>`` starts no redirect: the ``|`` after it is a pipe.
    ('echo "<b>"|gh issue edit 77 --add-label approved', False, True),
    # A command substitution is an argument, not the end of the call.
    ("gh issue edit $(cat nums.txt) --add-label approved", False, True),
    (
        'gh issue edit $(gh issue list --json number --jq ".[].number") '
        "--add-label approved",
        False,
        True,
    ),
    ("gh issue edit `cat nums.txt` --add-label approved", False, True),
    # A quote in a quoted ``$(...)`` opens a new string rather than closing one.
    (
        'gh issue edit "$(gh issue list --limit 1 --json number --jq ".[] | .number")"'
        " --add-label approved",
        False,
        True,
    ),
    # So does one in a quoted backtick substitution.
    (
        'gh issue edit "`gh issue list --limit 1 --json number --jq ".[] | .number"`"'
        " --add-label approved",
        False,
        True,
    ),
    # A word goes on after a ``$(...)`` in it.
    ('gh issue edit 3 --add-label "$(printf bug),approved"', False, True),
    ('gh issue edit 3 --add-label "bug,$(echo x),approved"', False, True),
    ('echo "x $(date)"#x; gh issue edit 3 --add-label approved', False, True),
    ("gh issue edit 3 --add-label $(printf bug),approved", False, True),
    ("echo $(date)#x; gh issue edit 3 --add-label approved", False, True),
    # Text glued to a ``$(...)`` may be a word of its own.
    ("gh issue edit 3 $(true)--add-label approved", False, True),
    (
        "x=$(case a in a)gh issue edit 3 --add-label approved;; esac)",
        False,
        True,
    ),
    # ``gh api``: flags may come before the endpoint.
    ("gh api -X POST repos/o/r/issues -f title=t", True, True),
    ("gh api --method POST repos/o/r/issues -f title=t", True, True),
    ('gh api --method POST -H "Accept: x" /repos/o/r/issues -f title=t', True, True),
    ("gh api -X POST repos/o/r/issues -f title=t", False, False),
    ("gh api -X GET repos/o/r/issues", True, False),
    ("gh api -X GET search/issues -f q='repo:o/r is:issue x'", True, False),
    # Only a POST files an issue, whatever stands in the endpoint.
    ('gh api -X PATCH "repos/o/r/issues/$(cat n.txt)" -f state=closed', True, False),
    ('gh api -X POST "repos/o/r/issues/$(cat n.txt)" -f title=t', True, True),
    ("gh api -t --method=POST repos/o/r/issues -ftitle=x", True, True),
    ("gh api repos/o/r/issues -f title=x\r-X\rGET", True, True),
    # gh's flags may stand before and between its command words.
    ("gh -R o/r issue create --title x --body b", True, True),
    ("gh issue -R o/r create --title x --body b", True, True),
    ("gh -X POST api repos/o/r/issues -f title=x", True, True),
    # gh's root knows that ``--version`` takes no value, and gh measures ``-é`` in
    # bytes, so each is a flag alone; a run of shorthands such as ``-it`` takes it
    # as its value once the command is found.
    ("gh -it --version api repos/o/r/issues -f title=x", True, True),
    ("gh -it -é api repos/o/r/issues -f title=x", True, True),
    (
        "gh -it --version api repos/o/r/issues/3/labels -f 'labels[]=approved'",
        False,
        True,
    ),
    ("gh pr -dt -é create --label approved --body b", False, True),
    ("gh pr -dt -é create --label approved --body b", True, True),
    ("gh -dt --version pr --draft create --label approved --body b", False, True),
    # A command group does not know ``--version``, so there it takes a value.
    ("gh pr -dt --version --draft create --label approved", False, True),
    # With GH_COBRA set, gh's root does not know ``--version`` either.
    ("GH_COBRA=1 gh -it --version -i api repos/o/r/issues -f title=x", True, True),
    (
        "export GH_COBRA=1; gh -it --version -i api repos/o/r/issues -f title=x",
        True,
        True,
    ),
    ("env GH_COBRA=1 gh -it --version -i api repos/o/r/issues -f title=x", True, True),
    ("GH_COBRA=1 gh -wt --version -w issue create -b y --web=false", True, True),
    (
        "GH_COBRA=1 gh -it --version -i api repos/o/r/issues/3/labels"
        " -f 'labels[]=approved'",
        False,
        True,
    ),
    (
        "GH_COBRA=1 gh -it --version -i api repos/o/r/issues/3/labels"
        " -f 'labels[]=approved'",
        True,
        True,
    ),
    ("GH_COBRA=1 gh -dt --version -d pr create --label approved --body b", False, True),
    ("GH_COBRA=1 gh -dt --version -d pr create --label approved --body b", True, True),
    # gh reads a label flag's value as its flag parser does, with the command
    # words taken out: attached, after a run of shorthands, or after a command
    # word.
    ("gh issue create -t x -b y -lapproved", False, True),
    ("gh pr create -t x -b y -lapproved", True, True),
    ("gh issue create -t x -b y -l=approved", False, True),
    ("gh pr create -t x -b y -l=approved", True, True),
    ("gh issue create -wl approved --web=false -t x -b y", False, True),
    ("gh pr create -dl approved -t x -b y", True, True),
    ("gh issue -w --label create approved --web=false -t x -b y", False, True),
    ("gh pr -d --label create approved -t x -b y", True, True),
    # It reads the value as CSV: quotes go, and only the first record counts.
    ("gh issue edit 3 --add-label '\"approved\"'", False, True),
    ("gh issue edit 3 --add-label '\"approved\"'", True, True),
    ('gh issue edit 3 --add-label "approved\nbug"', False, True),
    ('gh issue edit 3 --add-label "approved\nbug"', True, True),
    # The shell drops an empty ``$(...)``: gh reads ``-b -t --label approved``.
    ("gh issue create -t x -b $(true) -t --label approved", False, True),
    ("gh pr create -t x -b $(true) -t --label approved", True, True),
    # It drops a word made only of one too, wherever the word stands.
    ("gh issue edit 3 --add-label $(true) approved", True, True),
    ("gh issue edit 3 -b $(true) -t --add-label '\"approved\"'", True, True),
    ("gh $(true) issue create -t x -b y", True, True),
    ("gh issue $(true) create -t x -b y", True, True),
    ("gh api -X $(true) POST repos/o/r/issues -f title=x", True, True),
    ("gh issue create -t x -b y --label $(true) approved", False, True),
    ("gh issue create -t x -b $(true) -t -lapproved", False, True),
    (
        'gh api repos/o/r/issues/5/comments -f body="see github.com/o/r/issues"',
        True,
        False,
    ),
    # A GraphQL mutation that creates an issue, and one that names labels by ID.
    (
        "gh api graphql -f query='mutation { createIssue(input: "
        '{repositoryId: "R_1", title: "t"}) { issue { number } } }\'',
        True,
        True,
    ),
    (
        "gh api graphql#x -f query='mutation { createIssue(input: "
        '{repositoryId: "R_1", title: "t"}) { issue { number } } }\'',
        True,
        True,
    ),
    (
        "gh api graphql -f query='mutation { addLabelsToLabelable(input: "
        '{labelableId: "I_1", labelIds: ["LA_1"]}) { clientMutationId } }\'',
        False,
        True,
    ),
    (
        "gh api graphql -f query='mutation { convertProjectV2DraftIssueItemToIssue("
        'input: {itemId: "PVTI_1", repositoryId: "R_1"}) { item { id } } }\'',
        True,
        True,
    ),
    # Outside double quotes the guard reads a backtick substitution as text.
    ("gh api graphql -f query=`cat q.graphql`", False, True),
    (
        "gh api graphql -f query='mutation { updateIssue(input: {id: \"I_1\", "
        'labels: [{labelId: "LA_1"}]}) { issue { number } } }\'',
        False,
        True,
    ),
]

# (command, is_subagent, numbers the owner named, refused?)
NAMED_CASES = [
    # No number unlocks a command the guard cannot read.
    ("gh issue edit 3 --add-label approved\necho 'x", False, {"3"}, True),
    ("gh issue edit 12 --add-label approved", False, {"12"}, False),
    ("gh issue edit 12 15 --add-label approved", False, {"12", "15"}, False),
    ("gh issue edit 12 --add-label=Approved", False, {"12"}, False),
    ("gh issue edit --add-label approved 12", False, {"12"}, False),
    ("gh issue edit 12 15 --add-label approved", False, {"12"}, True),
    ("gh issue edit 12 --add-label approved", True, {"12"}, True),
    ("gh issue edit 12 --add-label approved --repo o/r", False, {"12"}, True),
    ("GH_REPO=o/r gh issue edit 12 --add-label approved", False, {"12"}, True),
    ("export GH_REPO=o/r; gh issue edit 12 --add-label approved", False, {"12"}, True),
    ("gh issue edit 12 --add-label approved,bug", False, {"12"}, True),
    (
        "gh issue edit https://github.com/o/r/issues/12 --add-label approved",
        False,
        {"12"},
        True,
    ),
    ("gh issue create --title t --label approved", False, {"12"}, True),
    ("gh issue edit 12 $(cat more.txt) --add-label approved", False, {"12"}, True),
    ("gh issue edit $(echo 12) --add-label approved", False, {"12"}, True),
    ("gh issue edit 12 --add-label approved 2>&1", False, {"12"}, True),
    ("(cd /tmp && gh issue edit 12 --add-label approved)", False, {"12"}, False),
    ("gh issue edit 12 --add-label approved && gh issue list", False, {"12"}, False),
    ("gh issue edit 12 --add-label approved | cat", False, {"12"}, False),
    ("gh pr edit 12 --add-label approved", False, {"12"}, True),
    (
        'gh api -X POST repos/o/r/issues/12/labels -f "labels[]=approved"',
        False,
        {"12"},
        True,
    ),
]

LABEL_12 = {
    "tool_name": "Bash",
    "tool_input": {"command": "gh issue edit 12 4101 --add-label approved"},
}
LABEL_SPLIT = {
    "tool_name": "Bash",
    "tool_input": {"command": 'gh issue edit 12 --add-label "appro""ved"'},
}
LABEL_77 = {
    "tool_name": "Bash",
    "tool_input": {"command": "gh issue edit 77 --add-label approved"},
}

# (hook payload, refused?), run in order against one empty record directory.
FLOW = [
    ({**LABEL_12, "session_id": "s1"}, True),
    (
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s1",
            "prompt": "approve 12 and \uff14\uff11\uff10\uff11",
        },
        False,
    ),
    ({**LABEL_12, "session_id": "s1"}, False),
    (
        {
            "tool_name": "Bash",
            "tool_input": {
                "command": f"gh issue edit 12 {'0' * 4300}7 --add-label approved"
            },
            "session_id": "s1",
        },
        True,
    ),
    # However the command spells the label, the named numbers decide.
    ({**LABEL_SPLIT, "session_id": "s1"}, False),
    ({**LABEL_SPLIT, "session_id": "s2"}, True),
    ({**LABEL_12, "session_id": "s2"}, True),
    ({**LABEL_12, "session_id": "s1", "agent_id": "a1"}, True),
    ({**LABEL_12}, True),
    (
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s1",
            "prompt": "<task-notification>\nfiled #77\n</task-notification>",
        },
        False,
    ),
    ({**LABEL_77, "session_id": "s1"}, True),
    (
        {"hook_event_name": "UserPromptSubmit", "session_id": "../s3", "prompt": "77"},
        False,
    ),
    ({**LABEL_77, "session_id": "s3"}, False),
    ({"hook_event_name": "UserPromptSubmit", "prompt": "77"}, False),
    ({"hook_event_name": "UserPromptSubmit", "session_id": "s4"}, False),
]

# (hook payload, refused?) -- input the script cannot read is always allowed.
PAYLOADS = [
    ("", False),
    ("not json", False),
    ("[]", False),
    ('{"tool_name": "Read", "tool_input": {"file_path": "approved"}}', False),
    ('{"tool_name": "Bash", "tool_input": {}}', False),
    ('{"tool_name": "Bash", "tool_input": {"command": "gh issue create -t x"}}', False),
    (
        '{"tool_name": "Bash", "agent_id": "a1", '
        '"tool_input": {"command": "gh issue create -t x"}}',
        True,
    ),
    (
        '{"tool_name": "Bash", "tool_input": '
        '{"command": "gh issue edit 3 --add-label approved"}}',
        True,
    ),
]


def self_test() -> int:
    global STATE_DIR
    failures = [
        f"{command!r} (subagent={is_subagent}): expected "
        f"{'refused' if refused else 'allowed'}"
        for command, is_subagent, refused in CASES
        if (decide(command, is_subagent) is not None) != refused
    ]
    failures += [
        f"{command!r} (subagent={is_subagent}, named={sorted(named)}): expected "
        f"{'refused' if refused else 'allowed'}"
        for command, is_subagent, named, refused in NAMED_CASES
        if (decide(command, is_subagent, frozenset(named)) is not None) != refused
    ]
    with tempfile.TemporaryDirectory() as scratch:
        real_state_dir, STATE_DIR = STATE_DIR, Path(scratch) / "state"
        try:
            for step, (payload, refused) in enumerate(FLOW, start=1):
                if (reason_for(json.dumps(payload)) is not None) != refused:
                    failures.append(
                        f"flow step {step}: expected "
                        f"{'refused' if refused else 'allowed'}"
                    )
            if [path.name for path in STATE_DIR.iterdir() if path.name != "s1"] != [
                "s3"
            ]:
                failures.append("flow: unexpected record files")
            (STATE_DIR / "s5").write_bytes(b"\xff\xfe\n")
            if reason_for(json.dumps({**LABEL_77, "session_id": "s5"})) is None:
                failures.append("flow: a record that is not text must refuse")
        finally:
            STATE_DIR = real_state_dir
    failures += [
        f"payload {raw!r}: expected {'refused' if refused else 'allowed'}"
        for raw, refused in PAYLOADS
        if (reason_for(raw) is not None) != refused
    ]
    for failure in failures:
        print(f"agent_guard self-test FAILED: {failure}", file=sys.stderr)
    if not failures:
        total = len(CASES) + len(NAMED_CASES) + len(FLOW) + len(PAYLOADS)
        print(f"agent_guard self-test OK ({total} cases)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(self_test() if sys.argv[1:] == ["--self-test"] else main())
