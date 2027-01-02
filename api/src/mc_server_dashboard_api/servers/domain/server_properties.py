"""Minimal ``server.properties`` line rewrites.

The at-rest ``server.properties`` must sometimes be rewritten so what the server
binds matches what the platform tracks: the ``server-port`` line is kept in sync
with the DB ``game_port``, and the RCON keys are enforced so the console /
graceful-stop path works out of the box. These are pure helpers that do the line edits,
preserving every other line and its order, or appending a key when the file has no such
line. A wholly absent file is the caller's decision, not this module's: the restore,
config-overrides and resource-pack assign paths pass an empty body to
:func:`apply_platform_properties`, so the file they seed carries the whole platform
half, while unassigning a pack skips the write altogether rather than publishing a file
that holds nothing.

Mojang's ``server.properties`` is a Java ``.properties`` file, so every helper here
READS it through :func:`_parse`, a ``java.util.Properties.load``-compatible logical
line reader: ``key=value``, ``key:value`` and ``key value`` are one key, a line
ending in an odd backslash run continues onto the next, ``#`` and ``!`` start
comments, escapes (``rcon\\.password``, ``\\uXXXX``) resolve in keys and values, and
a repeated key takes its LAST occurrence. Matching only ``key=`` would let a respelled
platform-managed key past the guard. The Worker parses the same file with the same rules
(``worker/internal/javaproperties``), and the two test tables (``PARITY_CASES`` /
``parityCases``) are mirrored to keep them from drifting.

WRITES stay canonical: :func:`_set_property` always emits ``key=value``, never a
respelling -- but it does emit ``java.util.Properties.store``'s escapes, so what a
caller submits is what ``Properties.load`` reads back. Unescaped, a newline in an
override value would turn the rest of the value into further property lines, below the
platform's own and therefore the ones Java reads. Everything outside printable ASCII is
spelled as the ``\\uXXXX`` escape ``Properties.store`` emits, so a written line is pure
ASCII and reads the same whichever charset the file is later decoded in: by the server,
as latin-1 before Minecraft 1.20 and as UTF-8 first from 1.20, or by the webui's
charset-aware file editor. A Japanese ``resource-pack-prompt`` therefore reaches every
server version as itself, and the editor saves back the very line it read. Untouched
bytes are spliced through verbatim, so a file the platform did not write to is preserved
exactly.
"""

from __future__ import annotations

import json
import re
import secrets
import string
from collections.abc import Iterable, Iterator, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import NamedTuple

from mc_server_dashboard_api.archive_member import MAX_SERVER_PROPERTIES_BYTES

SERVER_PORT_KEY = "server-port"
_ENABLE_RCON_KEY = "enable-rcon"
_RCON_PORT_KEY = "rcon.port"
_RCON_PASSWORD_KEY = "rcon.password"
_RESOURCE_PACK_KEY = "resource-pack"
_RESOURCE_PACK_SHA1_KEY = "resource-pack-sha1"
_REQUIRE_RESOURCE_PACK_KEY = "require-resource-pack"
_RESOURCE_PACK_PROMPT_KEY = "resource-pack-prompt"
_SYNC_CHUNK_WRITES_KEY = "sync-chunk-writes"

# The in-container RCON port the worker connects to. It is never
# published to the host at this port: the container driver drops the host RCON
# publication when it has a network, and publishes it on a host port the
# Docker daemon assigns per server when it has none. So a fixed value is
# fine across servers.
RCON_PORT = 25575

# The per-server RCON password's length and characters. The password
# lives only in server.properties (the worker reads it there); it is never
# persisted in the DB. Its characters are the URL-safe ones less the hexadecimal
# digits and "u" and "U": Java 7, 8 and 11 complete a \uXXXX escape
# cut off at the end of a line from what their line buffer holds past it, which
# after a start's seed is this password as far as its line reaches, so with none
# of those characters every such escape there throws, and what they read of the
# platform's keys does not depend on the password. Past the password line the
# buffer can hold the seed's resource-pack lines (start_properties_seed).
# 43 characters drawn from these 40 hold about 229 bits.
_RCON_PASSWORD_LENGTH = 43
_RCON_PASSWORD_ALPHABET = "".join(
    sorted(
        set(string.ascii_letters + string.digits + "-_")
        - set(string.hexdigits)
        - set("uU")
    )
)


def new_rcon_password() -> str:
    """Generate a fresh per-server RCON secret (the default token generator).

    One number below 40 ** 43, drawn uniformly, written as its 43 digits in base
    40 over the alphabet: each password is as likely as 43 characters drawn one
    at a time would make it. One draw reads the random source about once, where a draw
    per character reads it at least 43 times. Each read gives up the GIL, and beside a
    thread walking a crafted file each can wait milliseconds to take it back.
    """

    base = len(_RCON_PASSWORD_ALPHABET)
    number = secrets.randbelow(base**_RCON_PASSWORD_LENGTH)
    digits = []
    for _ in range(_RCON_PASSWORD_LENGTH):
        number, digit = divmod(number, base)
        digits.append(_RCON_PASSWORD_ALPHABET[digit])
    return "".join(digits)


# The ``server.properties`` keys the platform owns: their values come from the
# DB row or from a platform decision, never from the user. Defined
# here, once, so every write path to the file consults the same set instead of
# growing its own list -- the configuration path (``manage_server``), the files
# path (``application/files``), and the import/restore path (``export_import``).
#
# - ``server-port`` tracks the DB ``game_port``.
# - The RCON triple is the credential the worker reaches the server with;
#   ``rcon.password`` lives ONLY in this file, so the file is its sole source of
#   truth.
# - The resource-pack keys are written from the assignment row by
#   :func:`set_resource_pack_properties` / :func:`clear_resource_pack_properties`,
#   and each start of a server with a port writes them again from the row, the URL
#   from the current public base URL (:func:`start_properties_seed`).
PLATFORM_MANAGED_KEYS: frozenset[str] = frozenset(
    {
        SERVER_PORT_KEY,
        _ENABLE_RCON_KEY,
        _RCON_PORT_KEY,
        _RCON_PASSWORD_KEY,
        _RESOURCE_PACK_KEY,
        _RESOURCE_PACK_SHA1_KEY,
        _REQUIRE_RESOURCE_PACK_KEY,
        _RESOURCE_PACK_PROMPT_KEY,
    }
)

# The four keys one resource-pack assignment owns: the set
# :func:`clear_resource_pack_properties` removes when a server has no pack, and the
# set each start replaces with its seed's lines, named once so the removal, the
# re-apply path and the start cannot drift apart. The Worker's list is pinned to
# the same contract file as this one, ``proto/contract/resource_pack_keys.json``.
RESOURCE_PACK_KEYS: frozenset[str] = frozenset(
    {
        _RESOURCE_PACK_KEY,
        _RESOURCE_PACK_SHA1_KEY,
        _REQUIRE_RESOURCE_PACK_KEY,
        _RESOURCE_PACK_PROMPT_KEY,
    }
)


# What the server reads of a resource-pack key the file does not hold. It writes these
# lines itself at its first start. The other managed keys have no entry: a start's seed
# always writes them, so a file without one is a file that lost it.
_READ_WHEN_ABSENT: dict[str, list[str]] = {
    _RESOURCE_PACK_KEY: [""],
    _RESOURCE_PACK_SHA1_KEY: [""],
    _REQUIRE_RESOURCE_PACK_KEY: ["false"],
    _RESOURCE_PACK_PROMPT_KEY: [""],
}


class _Property(NamedTuple):
    """One logical property line, as ``java.util.Properties.load`` sees it.

    ``start`` and ``end`` are byte offsets into the parsed content: the first byte
    of the natural line the property begins on, and the first byte past the
    terminator that ends it. A backslash continuation spans several natural lines
    yet is ONE property, so dropping ``content[start:end]`` drops all of them --
    leaving a tail behind would keep the value alive AND corrupt the next line.

    A named tuple rather than a frozen dataclass: just as immutable, and about
    half the cost to build, which a parse pays once per line.
    """

    key: str
    value: str
    start: int
    end: int


# The characters ``Properties.load`` counts as blanks: space, tab and form feed.
# No CR/LF (those terminate a line) and no other Unicode whitespace: its grammar
# names exactly these three, whether it reads an ``InputStream`` (a pre-1.20
# server) or a ``Reader`` (1.20+), so the file's charset does not enter into it.
_BLANKS = b" \t\f"

# The escapes ``java.util.Properties.store`` emits for a character that would
# otherwise be read as structure rather than text. A newline is the dangerous one
# (it ends the line, so the rest of a value becomes property lines of its own) and a
# trailing backslash the subtle one (an odd run continues the logical line onto the
# next, swallowing it).
_ESCAPES = {"\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t", "\f": "\\f"}

# The characters that carry meaning only in a LEADING position within a value: a
# blank there is padding the reader skips, and ``=`` / ``:`` / ``#`` / ``!`` read
# as the separator or as a comment marker. Inside a key each of them still ends
# it, so a key escapes them everywhere -- as ``Properties.store`` does.
_SPECIALS = frozenset("=:#! ")


# The reader below scans with compiled patterns and bytes methods, never a
# Python loop per byte: the comparison guard parses a body of up to the edit size limit
# on every guarded write, and a byte-at-a-time walk would cost seconds of CPU per
# request there. Each pattern is the bulk form of one rule of the grammar, and every
# quantifier is possessive, so none of them backtracks into what it has already matched.

# A whole property line with no backslash in it -- the shape nearly every line
# of a real file has -- read in one match: leading blanks, a key that does not
# start a comment, the separator (as in :data:`_KEY_SEPARATOR`), the value and
# the terminator. With no backslash, nothing continues and nothing is escaped,
# so the key and value are their bytes as they stand; any other line fails the
# match and takes the general path.
_PLAIN_PROPERTY = re.compile(
    rb"[ \t\f]*+([^\\=: \t\f\r\n#!][^\\=: \t\f\r\n]*+)"
    rb"[ \t\f]*+(?:[=:][ \t\f]*+)?+([^\\\r\n]*+)(?:\r\n?+|\n|\Z)"
)

# One natural line: its text, then the terminator that ends it. ``\\r\\n``, a
# lone ``\\r`` and a lone ``\\n`` all terminate a line, as they do for
# ``Properties.load``, with ``\\r\\n`` taken whole; an unterminated final line
# runs to the end.
_NATURAL_LINE = re.compile(rb"([^\r\n]*+)(?:\r\n?+|\n)?+")

# A run of lines ``Properties.load`` skips outright: blank ones and ``#`` / ``!``
# comments, each with its terminator. A comment never continues, whatever it
# ends in. An unterminated last line is left to the line-at-a-time path.
_SKIPPED_LINES = re.compile(rb"(?:[ \t\f]*+(?:[#!][^\r\n]*+)?+(?:\r\n?+|\n))*+")

# A run of terminated lines that are a lone backslash, blanks aside: each is a
# zero-length continuation, so the next line is read as the START of the
# logical line.
_LONE_BACKSLASH_LINES = re.compile(rb"(?:[ \t\f]*+\\(?:\r\n?+|\n))*+")

# A run of terminated lines that each end in an odd backslash run, so each
# continues onto the next. A backslash pairs with the byte after it, so the
# odd run's last backslash is the one left unpaired before the terminator.
_CONTINUED_LINES = re.compile(rb"(?:(?:[^\\\r\n]++|\\[^\r\n])*+\\(?:\r\n?+|\n))*+")

# Where one natural line continues onto the next: its odd run's last backslash,
# the terminator, and the leading blanks of the line that follows -- all three
# dropped from the logical line.
_LINE_CONTINUATION = re.compile(rb"\\(?:\r\n?+|\n)[ \t\f]*+")

# A key, then what separates it from its value. The key is everything up to
# the first UNESCAPED ``=``, ``:`` or blank, where a backslash escapes whatever
# byte follows it; the separator is blanks, then one optional ``=`` / ``:``,
# then further blanks.
_KEY_SEPARATOR = re.compile(
    rb"((?:[^\\=: \t\f]++|\\.?+)*+)[ \t\f]*+(?:[=:][ \t\f]*+)?+", re.DOTALL
)

# One escape: ``\\uXXXX`` -- with the low-surrogate escape that may follow it --
# or a backslash and whatever single character follows it, if any.
_ESCAPE = re.compile(
    r"\\(?:u([0-9a-fA-F]{4})(?:\\u([dD][c-fC-F][0-9a-fA-F]{2}))?+|(.?+))",
    re.DOTALL,
)

# One escape that is a backslash and the single character it escapes, and what
# each such character reads as: four name a control character, and every other
# one -- ``\\``, ``=``, ``:``, a blank -- reads as itself.
_SIMPLE_ESCAPE = re.compile(r"\\(.)", re.DOTALL)
_SIMPLE_ESCAPES = str.maketrans({"t": "\t", "r": "\r", "n": "\n", "f": "\f"})


def _natural_line(content: bytes, offset: int) -> tuple[bytes, int]:
    """Return the line at *offset* without its terminator, and the next offset.

    See :data:`_NATURAL_LINE`. Splitting on ``\\n`` alone would fold a
    CR-separated pair into one line and hide the second half of it from every
    caller here.
    """

    line = _NATURAL_LINE.match(content, offset)
    assert line is not None  # every part of the pattern is optional
    return line[1], line.end()


def _match_end(pattern: re.Pattern[bytes], content: bytes, offset: int) -> int:
    """Return how far *pattern*, a run that may be empty, reaches from *offset*."""

    run = pattern.match(content, offset)
    assert run is not None  # an empty run always matches
    return run.end()


def _ends_with_odd_backslash(line: bytes) -> bool:
    """True when *line* ends in an odd backslash run, so it continues onto the next.

    An even run is a sequence of escaped backslashes and ends the logical line.
    """

    return (len(line) - len(line.rstrip(b"\\"))) % 2 == 1


def _unescape(escape: re.Match[str]) -> str:
    """Return the text one :data:`_ESCAPE` match spells.

    A high-surrogate escape IMMEDIATELY followed by a low-surrogate one spells
    ONE supplementary character -- the pair of UTF-16 units ``Properties.store``
    writes it as -- so both escapes are combined into it, which is what
    ``Properties.load`` reads and what makes a :func:`_escape_char` write of an
    astral character round-trip. An unpaired half stays the lone
    surrogate a Java string holds; a Python string carries one, so the decode
    loses nothing and stays injective.
    """

    unit, low, char = escape.groups()
    if unit is None:
        return char.translate(_SIMPLE_ESCAPES) if char else "\\"
    high = int(unit, 16)
    if low is None:
        return chr(high)
    if 0xD800 <= high <= 0xDBFF:
        return chr(0x10000 + ((high - 0xD800) << 10) + (int(low, 16) - 0xDC00))
    return chr(high) + chr(int(low, 16))


def _load_convert(raw: bytes) -> str:
    """Decode *raw* as latin-1 and resolve the ``.properties`` escapes.

    latin-1 is the decode ``Properties.load(InputStream)`` applies, but it is
    NOT chosen to mirror the server, whose decode depends on its version:
    latin-1 before Minecraft 1.20, UTF-8 first with a latin-1 fallback from
    1.20. It is chosen because it is a byte-preserving bijection: a
    ``server.properties`` that is not valid UTF-8 (a latin-1 ``motd`` is
    ordinary) decodes without raising, and two DIFFERENT byte sequences
    never collapse onto one value the way a lossy decode would -- which is what
    keeps the comparison guard honest. The two charsets disagree only on
    non-ASCII bytes, never on the ASCII structure this parse walks (a UTF-8
    multi-byte sequence holds no ASCII byte), so where a 1.20+ server reads the
    file differently, it is only in the text of a non-ASCII key or value.

    A malformed ``\\uXXXX`` -- which the reference implementation rejects with an
    exception -- yields the literal ``u`` and whatever followed it, so the guard
    reads a hand-mangled file rather than turning an ordinary write into a 500.
    Such a file makes the Java server refuse to load it at all, so there is no
    "right" value to agree on anyway. A lone trailing backslash stays itself.

    Text with no ``\\u`` in it, so that every escape is a single character, is
    resolved without a Python call per escape: one split into literal runs and
    escaped characters, one translation of the escaped characters together.
    """

    text = raw.decode("latin-1")
    if "\\" not in text:
        return text
    if "\\u" in text:
        return _ESCAPE.sub(_unescape, text)
    parts = _SIMPLE_ESCAPE.split(text)
    parts[1::2] = "".join(parts[1::2]).translate(_SIMPLE_ESCAPES)
    return "".join(parts)


def _split_key_value(line: bytes) -> tuple[str, str]:
    """Split one logical line (already left-trimmed) into its decoded key and value.

    The key runs to the first UNESCAPED ``=``, ``:`` or blank. Blanks after it,
    then one optional ``=`` / ``:``, then further blanks are skipped
    (:data:`_KEY_SEPARATOR`); everything left is the value, TRAILING whitespace
    included -- Java keeps it, so ``25565 `` is not ``25565`` and the guard must
    not pretend otherwise.
    """

    match = _KEY_SEPARATOR.match(line)
    assert match is not None  # the pattern matches the empty key
    return _load_convert(match[1]), _load_convert(line[match.end() :])


def _parse(content: bytes) -> list[_Property]:
    """Return every property in *content*, in file order, parsed the Java way.

    Blank lines and ``#`` / ``!`` comments are dropped; a comment does NOT continue
    on a trailing backslash, while an ordinary line does. Once the continued line
    has text in it, its continuation is never itself a comment; until then -- a
    lone backslash, blanks aside, a zero-length continuation -- Java reads the
    next line as the START of the logical line, so a blank line there is skipped
    and a ``#`` / ``!`` line is a comment. At EOF a lone backslash
    is an empty key with an empty value, unless its line ends in ``\\r\\n``:
    after that terminator Java reads one more, empty, line before it sees EOF.
    A property's span starts at the first lone backslash leading into it, so
    dropping the property drops them too. Repeated keys are all returned --
    callers decide between "the value the server reads" (the last) and "every
    occurrence" (the guard, which must see an appended duplicate as the change
    it is).
    """

    return list(_properties(content))


def _properties(content: bytes) -> Iterator[_Property]:
    """Yield :func:`_parse`'s properties one at a time.

    For a reader that keeps only some of them: the guard reads a file of up to
    4 MiB, and a list of every property of a file of short lines holds about
    240 MiB.
    """

    offset = 0
    while offset < len(content):
        start = offset
        plain = _PLAIN_PROPERTY.match(content, offset)
        if plain is not None:
            offset = plain.end()
            key, value = plain[1].decode("latin-1"), plain[2].decode("latin-1")
            yield _Property(key, value, start, offset)
            continue
        line, offset = _natural_line(content, offset)
        line = line.lstrip(_BLANKS)
        if line == b"\\" and offset < len(content):
            offset = _match_end(_LONE_BACKSLASH_LINES, content, offset)
            # Past the run, a lone backslash is left only as the file's last
            # line, so this is the line the logical line starts on.
            if offset < len(content):
                line, offset = _natural_line(content, offset)
                line = line.lstrip(_BLANKS)
        if line == b"\\" and content.endswith(b"\r\n"):
            continue
        if not line or line[:1] in (b"#", b"!"):
            offset = _match_end(_SKIPPED_LINES, content, offset)
            continue
        if _ends_with_odd_backslash(line):
            # Every line that continues in turn is found in one scan and
            # joined into one buffer -- linear in the file, never a copy of
            # the line so far per continuation. Not by re.sub,
            # which holds an object per joint until it returns: 240 MiB for
            # 4 MiB of lines of a character and a backslash. The
            # line the run stops at ends the logical line: it ends in an even
            # run, or it is the file's last line, whose odd run has no next
            # line to continue onto and is dropped.
            continued_end = _match_end(_CONTINUED_LINES, content, offset)
            last, end = _natural_line(content, continued_end)
            last = last.lstrip(_BLANKS)
            if _ends_with_odd_backslash(last):
                last = last[:-1]
            middle = bytearray()
            kept = offset
            for joint in _LINE_CONTINUATION.finditer(content, offset, continued_end):
                middle += content[kept : joint.start()]
                kept = joint.end()
            middle += content[kept:continued_end]
            line = line[:-1] + middle.lstrip(_BLANKS) + last
            offset = end
        key, value = _split_key_value(line)
        yield _Property(key, value, start, offset)


def _normalize(content: bytes) -> bytes:
    """Return *content* ending in the single trailing newline Mojang's files carry."""

    return content if content.endswith(b"\n") else content + b"\n"


def _raw_values(content: bytes, key: str) -> list[str]:
    """Return every value *content* gives *key*, in file order.

    Every occurrence matters, not just the last: Java's ``Properties.load`` is
    last-occurrence-wins, so an appended second line for a key is what the server
    actually reads -- and comparing the whole list is what makes leaving the
    original line intact and appending a respelled one show up as a change.
    """

    return [prop.value for prop in _parse(content) if prop.key == key]


def _get_property(content: bytes, key: str) -> str | None:
    """Return *key*'s value in the occurrence Java keeps (the last), or ``None``.

    ``None`` means *key* is absent. The value is :func:`_load_convert`'s latin-1
    decode, which is how a pre-1.20 server reads it; a 1.20+ server reads a
    non-ASCII UTF-8 value differently.
    """

    values = _raw_values(content, key)
    return values[-1] if values else None


def _clear_property(content: bytes, key: str) -> bytes:
    """Return *content* with EVERY property line for *key* removed.

    Every one, not just the first: a second line for the same key is what Java
    reads, so a clear that left it behind would leave the pack the archive named
    live for the server. Bytes outside the removed ranges are
    spliced through untouched, so unrelated lines keep their exact encoding.
    """

    out = bytearray()
    cursor = 0
    for prop in _parse(content):
        if prop.key != key:
            continue
        out += content[cursor : prop.start]
        cursor = prop.end
    out += content[cursor:]
    return bytes(out)


def _escape_char(char: str) -> str:
    """Return the spelling *char* is written as, inside a key or inside a value.

    A structural character takes its :data:`_ESCAPES` spelling; anything outside
    printable ASCII becomes the Unicode escape ``Properties.store`` emits for it,
    one per UTF-16 unit, so a code point above the BMP is written as the
    surrogate pair a Java string holds it as. The backslashes emitted here are
    output, never input to another pass, so a literal backslash in the text is
    still the one thing that doubles.

    The threshold is ``Properties.store(OutputStream)``'s own -- escape
    everything outside ``0x20``-``0x7E`` -- and NOT "whatever latin-1 cannot
    hold", because not every reader decodes the file as latin-1. A raw ``0xE9``
    byte is the right ``e``-acute to a latin-1 reader alone: from 1.20 the
    server reads the file as UTF-8 first and falls back to latin-1 for the WHOLE
    file when it is not valid UTF-8, so that one byte in an otherwise-UTF-8 file
    turns every other UTF-8 value in it (a Japanese ``motd``) into mojibake --
    and the webui's file editor, which picks the charset by the same rule,
    shows them mangled too. A pure-ASCII escape reads the same in
    either charset, so it is the right spelling to EVERY reader without knowing
    the server's version or the file's current charset, and costs nothing --
    printable ASCII writes are unchanged, and ``Properties.load`` reads the
    escape as the very character it spells.
    """

    if char in _ESCAPES:
        return _ESCAPES[char]
    if 0x20 <= ord(char) <= 0x7E:
        return char
    units = char.encode("utf-16-be", "surrogatepass").hex().upper()
    return "".join("\\u" + units[i : i + 4] for i in range(0, len(units), 4))


def _escape_key(key: str) -> str:
    """Return *key* spelled so ``Properties.load`` reads it back verbatim.

    Every :data:`_SPECIALS` character is escaped wherever it sits, because each
    would otherwise end the key -- or, first on the line, start a comment.
    """

    return "".join(
        "\\" + char if char in _SPECIALS else _escape_char(char) for char in key
    )


def _escape_value(value: str) -> str:
    """Return *value* spelled so ``Properties.load`` reads it back verbatim.

    :func:`_escape_char` applies to every character, while a :data:`_SPECIALS`
    character only needs escaping as the FIRST character -- past the separator
    they are ordinary text, so a ``motd`` or a resource-pack URL keeps the
    readable spelling an operator expects to find in the file.
    """

    escaped = "".join(_escape_char(char) for char in value)
    return "\\" + escaped if value[:1] in _SPECIALS else escaped


def _set_property(content: bytes, key: str, value: str) -> bytes:
    """Return *content* with *key* set to *value*, canonically and exactly once.

    The first property line for *key* is replaced in place by ``key=value``, in the
    canonical spelling whatever spelling it had; every later line for the key is
    removed, because Java would read that one instead. When the file has no such
    line, ``key=value`` is appended, after ending a dangling continuation the
    way :func:`_rewrite` does, so the line is not swallowed into the one above
    it. Other lines and their order are preserved.

    Key and value are escaped on the way out (:func:`_escape_key`,
    :func:`_escape_value`), so caller-supplied text is written as ONE property
    line saying exactly what was submitted -- the write side of the same Java
    rules :func:`_parse` reads with, and what keeps an override value from
    injecting further lines.

    The escaped line is pure ASCII, because :func:`_escape_char` has already
    spelled everything outside ``0x20``-``0x7E`` as an escape -- so the latin-1
    encode (the encoding ``Properties.load(InputStream)`` reads the file in) is
    total, and every reader of the file agrees on what was submitted whichever
    encoding it assumes.
    """

    new_line = f"{_escape_key(key)}={_escape_value(value)}".encode("latin-1")
    props = _parse(content)
    matches = [prop for prop in props if prop.key == key]
    if not matches:
        closer = b""
        if _ends_in_dangling_continuation(content, props):
            closer = _continuation_end(content, props[-1])
        if content and not content.endswith(b"\n"):
            content += b"\n"
        return content + closer + new_line + b"\n"
    out = bytearray()
    cursor = 0
    for index, prop in enumerate(matches):
        out += content[cursor : prop.start]
        if index == 0:
            out += new_line + b"\n"
        cursor = prop.end
    out += content[cursor:]
    return _normalize(bytes(out))


def _ends_in_dangling_continuation(content: bytes, props: list[_Property]) -> bool:
    """True when *content*'s last logical line continues onto whatever follows it.

    A line ending in an odd backslash run CONTINUES onto the next one. At EOF
    there is no next line, so the value simply ends -- until something is
    appended, which that continuation then swallows, merging the two into one
    property spelled as neither the file nor the write said. The appended key is
    then absent from the file the server reads, which is a setting the caller
    explicitly asked for silently dropped, so
    :func:`_rewrite` and :func:`_set_property` end the continuation before they
    append.

    Only the LAST logical line can dangle -- an earlier one would have consumed
    the line below it -- and it dangles only when its last natural line carries
    the odd run. That line belongs to a property only when the last property's
    span reaches EOF: a comment does not continue, so a file ending in ``#c\\``
    swallows nothing -- nor does one ending ``\\``, ``#c\\``, where the comment
    follows a zero-length continuation (:func:`_parse`).

    Neither this shape nor the file that has one is normal for a
    ``server.properties``; a hand-edited or truncated file is where it turns up.
    """

    if not props or props[-1].end != len(content):
        return False
    tail = content
    if tail.endswith(b"\r\n"):
        tail = tail[:-2]
    elif tail.endswith((b"\n", b"\r")):
        tail = tail[:-1]
    cut = max(tail.rfind(b"\n"), tail.rfind(b"\r"))
    return _ends_with_odd_backslash(tail[cut + 1 :].lstrip(_BLANKS))


def _continuation_end(content: bytes, prop: _Property) -> bytes:
    """Return the line that ends *content*'s dangling last property, *prop*.

    The line has to end the continuation without changing what
    ``Properties.load`` reads from the property it ends. An empty
    line does that whenever the logical line has something in it: its value ran
    to EOF, and an empty continuation is the same empty tail.

    Not when the logical line is EMPTY once its continuation is accumulated --
    every natural line of it is a lone backslash, blanks aside. Java reads
    ``"" = ""`` from that line only because EOF ends it; followed by an empty
    line, it reads the line as blank and the property is gone. ``=`` ends it as
    ``"" = ""`` instead. The ``=`` is for the empty line only: after ``k=v`` it
    would make the value ``v=``. An empty line that ends the file in ``\\r\\n``
    is no property at all (:func:`_parse`), so it never dangles and needs
    neither. All of it is what the JDK reads (checked in the tests).
    """

    lines = content[prop.start : prop.end].splitlines()
    if all(line.lstrip(_BLANKS) == b"\\" for line in lines):
        return b"=\n"
    return b"\n"


def _rewrite(
    content: bytes,
    props: list[_Property],
    values: Mapping[str, str],
    cleared: AbstractSet[str],
) -> bytes:
    """Return *content* with each *values* key set and each *cleared* key removed.

    The batched form of :func:`_set_property` and :func:`_clear_property`: one
    walk of *props* -- the caller's own :func:`_parse` of *content*, so a caller
    that already holds one does not pay for a second -- instead of a fresh full parse
    per key.

    Per key the outcome is the single-key helpers' own: the first property line
    for a *values* key is replaced in place by the canonical ``key=value`` and
    every later one is dropped, a key the file has no line for is appended, and a
    *cleared* key loses every line it has. *values* is applied in ITERATION ORDER, which
    is the order its appended lines land in. The result is NOT normalized; callers do
    that.

    An append is preceded by whatever it takes to make it its own logical line:
    the newline the content does not already end in, and -- when what is left
    after the removals still ends in a dangling continuation
    (:func:`_ends_in_dangling_continuation`) -- a line that ends that
    continuation and leaves it reading as it did (:func:`_continuation_end`), so
    the appended key is not swallowed into the line above.

    The removals are what decide whether the tail still dangles. Only a tail
    spliced through verbatim can -- once *cursor* reaches the end of *content*,
    the last property was either replaced by a canonical ``key=value`` line or
    removed along with the whole dangling line, and what an earlier property
    leaves behind ends its own logical line by construction.
    """

    lines = {
        key: f"{_escape_key(key)}={_escape_value(value)}".encode("latin-1")
        for key, value in values.items()
    }
    written: set[str] = set()
    out = bytearray()
    cursor = 0
    for prop in props:
        if prop.key not in lines and prop.key not in cleared:
            continue
        out += content[cursor : prop.start]
        cursor = prop.end
        if prop.key in lines and prop.key not in written:
            out += lines[prop.key] + b"\n"
            written.add(prop.key)
    out += content[cursor:]
    appended = [line for key, line in lines.items() if key not in written]
    if appended:
        if out and not out.endswith(b"\n"):
            out += b"\n"
        if cursor < len(content) and _ends_in_dangling_continuation(content, props):
            out += _continuation_end(content, props[-1])
        for line in appended:
            out += line + b"\n"
    return bytes(out)


def set_server_port(content: bytes, port: int) -> bytes:
    """Return ``content`` with its ``server-port`` line set to ``port``.

    Rewrites the first ``server-port`` property line in place and drops any later
    one; if the file has none, appends ``server-port=<port>``. Other lines and
    their order are preserved. An empty ``content`` yields a file with just the
    port line. The result always ends with a single trailing newline (Mojang's
    convention).

    The rewritten line is normalized to ``\n`` regardless of the file's existing
    line endings, so a CRLF file gains mixed endings on that one line. This is harmless:
    ``Properties.load`` ends a line at either.
    """

    return _set_property(content, SERVER_PORT_KEY, str(port))


def set_rcon_properties(content: bytes, *, password: str) -> bytes:
    """Return ``content`` with RCON enabled and its port/password enforced.

    ``enable-rcon=true`` and ``rcon.port=<RCON_PORT>`` are always set (rewritten in
    place or appended), so a fresh or imported ``server.properties`` with RCON off
    or a stray port is corrected. ``rcon.password`` is set to ``password`` only when
    the file has no live password line or its value is empty: a non-empty existing
    password is preserved -- in whatever spelling the file used, since "what the
    file already says" is read with the same Java rules the worker reads it with.
    It works only until the server's next start, which writes a fresh one.
    Other lines and their order are preserved; the result ends with a
    single trailing newline.
    """

    content = _set_property(content, _ENABLE_RCON_KEY, "true")
    content = _set_property(content, _RCON_PORT_KEY, str(RCON_PORT))
    if not _get_property(content, _RCON_PASSWORD_KEY):
        content = _set_property(content, _RCON_PASSWORD_KEY, password)
    return content


def new_server_properties(*, game_port: int, rcon_password: str) -> bytes:
    """Return the ``server.properties`` a newly created server is seeded with.

    The platform half -- ``server-port=<game_port>`` and the RCON triple
    -- then ``sync-chunk-writes=false``. Vanilla's default
    ``true`` opens region files ``O_DSYNC``, so on a host with slow synchronous
    writes a shutdown save takes minutes. That key is a default, not a
    platform-managed one: it is not in :data:`PLATFORM_MANAGED_KEYS`, so the
    user's own value replaces it and no platform write touches it again. This is
    the seed for a server that has no file yet, and the core of each start's and
    restart's seed (:func:`start_properties_seed`): over a file that exists the
    worker applies only the port, RCON and resource-pack lines, so such a file is
    never given the key, and an imported or restored server keeps what its file
    says.
    """

    content = set_rcon_properties(
        set_server_port(b"", game_port), password=rcon_password
    )
    return with_new_server_defaults(content)


def start_properties_seed(
    *,
    game_port: int,
    rcon_password: str,
    resource_pack: ResourcePackProperties | None,
) -> bytes:
    """Return the ``server.properties`` seed a start or a restart carries.

    :func:`new_server_properties`, after the lines of the server's pack
    (*resource_pack*, from its assignment row) as an assign writes them
    (:func:`set_resource_pack_properties`): ``resource-pack``,
    ``resource-pack-sha1``, ``require-resource-pack``, and
    ``resource-pack-prompt`` when the row has a prompt. The Worker replaces the
    file's lines of every :data:`RESOURCE_PACK_KEYS` key with the seed's, and
    drops those the seed has none for. So a server launches with the pack keys
    its row says, whatever its file held, the URL the current
    ``server.public_base_url`` makes, and a server with no pack launches with
    none of them. The pack's lines come first, so Java 7, 8 and 11 still hold
    the password line in the first bytes of their line buffer after the seed
    (:data:`_RCON_PASSWORD_ALPHABET`). Past the password line's length they can
    hold the pack's lines, whose hexadecimal digits can complete an escape cut
    off there: :func:`changed_platform_managed_keys` models them, given the pack.
    """

    seed = new_server_properties(game_port=game_port, rcon_password=rcon_password)
    return _resource_pack_seed_lines(resource_pack) + seed


def _resource_pack_seed_lines(resource_pack: ResourcePackProperties | None) -> bytes:
    """The lines of *resource_pack* a start's seed begins with, as an assign
    writes them (:func:`set_resource_pack_properties`), or none without a pack.

    :func:`start_properties_seed` renders the seed with them, and
    :func:`changed_platform_managed_keys` models that start with the same lines.
    """

    if resource_pack is None:
        return b""
    return set_resource_pack_properties(
        b"",
        url=resource_pack.url,
        sha1=resource_pack.sha1,
        require=resource_pack.require,
        prompt=resource_pack.prompt,
    )


def with_new_server_defaults(content: bytes) -> bytes:
    """Return ``content``, a new server's own file, with ``sync-chunk-writes=false``
    (:func:`new_server_properties`) unless it sets the key."""

    if _get_property(content, _SYNC_CHUNK_WRITES_KEY) is not None:
        return content
    return _set_property(content, _SYNC_CHUNK_WRITES_KEY, "false")


def _prompt_component(prompt: str) -> str:
    """Return *prompt* as the value ``resource-pack-prompt`` takes.

    The server parses the value as a JSON text component, in every version that
    has the key (1.17 on), and runs without a prompt when it cannot. A JSON
    string is the component that shows its text as typed. An empty prompt stays
    an empty value, which the server reads as no prompt.
    """

    return json.dumps(prompt, ensure_ascii=False) if prompt else ""


def set_resource_pack_properties(
    content: bytes,
    *,
    url: str,
    sha1: str,
    require: bool = False,
    prompt: str | None = None,
) -> bytes:
    """Return ``content`` with the resource pack keys set.

    ``resource-pack``, ``resource-pack-sha1``, and ``require-resource-pack`` are
    always set. ``resource-pack-prompt`` is set (:func:`_prompt_component`) only
    when ``prompt`` is not None; otherwise the existing value (if any) is left
    untouched.
    """

    content = _set_property(content, _RESOURCE_PACK_KEY, url)
    content = _set_property(content, _RESOURCE_PACK_SHA1_KEY, sha1)
    content = _set_property(
        content, _REQUIRE_RESOURCE_PACK_KEY, "true" if require else "false"
    )
    if prompt is not None:
        content = _set_property(
            content, _RESOURCE_PACK_PROMPT_KEY, _prompt_component(prompt)
        )
    return content


def apply_overrides(content: bytes, overrides: dict[str, str]) -> bytes:
    """Return ``content`` with each ``key=value`` pair in *overrides* applied.

    Each key is set via the same rewrite-or-append logic as the other helpers: the
    first property line for the key is rewritten in place (any later one for the
    same key is dropped); if none exists, ``key=value`` is appended. Other lines
    and their order are preserved; the result ends with a single trailing newline.

    These pairs are the one caller-supplied input this module writes, so the
    escaping :func:`_set_property` applies is what makes each override exactly one
    property line: a newline, a leading blank or a leading ``=``/``:`` in a value
    is written escaped, and reads back as the text that was submitted rather than
    as further lines the platform-managed-key guard never saw.
    """

    for key, value in overrides.items():
        content = _set_property(content, key, value)
    return _normalize(content)


def remove_keys(content: bytes, keys: AbstractSet[str]) -> bytes:
    """Return ``content`` with every line matching a key in *keys* removed.

    Every property line for each key is deleted entirely, in whatever spelling it
    used and including the continuation lines it spans. Other lines and their
    order are preserved; the result ends with a single trailing newline.

    One parse whatever the size of *keys*. Order does not matter: a removed property
    line is spliced out whole, so what is left parses exactly as it did.
    """

    return _normalize(_rewrite(content, _parse(content), {}, keys))


# What Java 7, 8 and 11 read.
#
# _parse reads a file as Properties.load of Java 16 and later does. The server
# of an older Minecraft runs on Java 7, 8 or 11 (the Worker's
# javaruntime.MajorsFor), and their Properties.load reads some files otherwise:
#
# - Java 7 and 8 keep the backslash state of a comment's last character into
#   the line after it, so a run of backslashes there ends or continues the
#   other way round. After a lone-backslash continuation they read a "#" or "!"
#   line as text, not as a comment.
# - Java 7 keeps a backslash that ends the file.
# - Java 7, 8 and 11 complete an escape cut off by the end of a key or value
#   from what an earlier line left in the reader's line buffer. Java 16
#   refuses the file instead.
# - Where loadConvert throws, on a \u without its four hex digits, _parse reads
#   the escape as text. A server up to Minecraft 1.13.2 starts with the
#   properties read before the throw, and one from 1.14 refuses to start.
#
# changed_platform_managed_keys must see a change any of them reads, so
# _older_java_readings reads a file as each of them does: a port of their
# LineReader, load0 and loadConvert, the line buffer included, that walks a
# natural line at a time and stops where load throws. Every difference needs a
# backslash at the end of a line or of the file, or a \u without its four hex
# digits, so a file with neither is read as _parse reads it and not walked
# again. Java 7 reads the file as Java 8 does but for its last line, so one walk
# serves both, and Java 11 reads it as _parse does unless a \u lacks its four
# hex digits.

# The Java versions the product runs a server on whose Properties.load reads
# some file differently from _parse.
_OLDER_JAVA_VERSIONS = (7, 8, 11)

# The first length of LineReader.lineBuf in Java 7, 8 and 11. It doubles each
# time a line fills it.
_JAVA_LINE_BUFFER = 1024

# A backslash ending a line or the file, or a "\u" not followed by four hex
# digits: what a file needs before Java 7 or 8 reads it otherwise than _parse
# does.
_OLDER_JAVA_DIFFERS = re.compile(rb"\\(?:[\r\n]|\Z)|\\u(?![0-9a-fA-F]{4})")

# A "\u" not followed by four hex digits: what a file needs before Java 11
# reads it otherwise than _parse does, by completing one cut off by the end of a
# key or value or by throwing on one.
_SHORT_UNICODE_ESCAPE = re.compile(rb"\\u(?![0-9a-fA-F]{4})")

# The escape a key or value ends inside: an unpaired backslash, or one with
# the "u" and the hex digits so far of a \uXXXX escape. loadConvert of Java 7,
# 8 and 11 reads its rest from the line buffer past the key or value.
_CUT_ESCAPE = re.compile(rb"(?<!\\)(?:\\\\)*+\\(u[0-9a-fA-F]{0,3}+)?+\Z")

# Text up to an escape "\u" without four hex digits after it, which loadConvert
# refuses. Every other escape is passed over whole, so a "\u" this reaches is
# one the backslash before it does not escape.
_MALFORMED_ESCAPE = re.compile(rb"(?:[^\\]++|\\[^u]|\\u[0-9a-fA-F]{4})*+\\u", re.DOTALL)

# A line's terminator, and about how many bytes of a file the older readers
# split into lines at a time: all of it at once is a bytes object per line,
# about 110 MiB for 4 MiB of short lines.
_TERMINATOR = re.compile(rb"\r\n?+|\n")
_LINES_AT_A_TIME = 8 * 1024


def _natural_lines(content: bytes) -> Iterator[bytes]:
    """Yield ``content.splitlines(keepends=True)``, a run of whole lines at a
    time, each run cut after a terminator."""

    start, size = 0, len(content)
    while start < size:
        cut = _TERMINATOR.search(content, start + _LINES_AT_A_TIME)
        end = size if cut is None else cut.end()
        yield from content[start:end].splitlines(keepends=True)
        start = end


class _Refused(Exception):
    """``Properties.load`` throws on the file."""


def _older_java_lines(
    content: bytes, *, legacy: bool
) -> Iterator[tuple[bytearray, int, int]]:
    """Yield each logical line ``Properties.LineReader`` reads from *content*.

    *legacy* is the reader of Java 7 and 8, otherwise it is Java 11's. Each is
    ``(buf, length, java7_length)``: the reader's line buffer, which still holds
    whatever earlier lines wrote past the line's *length*, and the length Java 7
    reads. The two differ only on the last line of a file that ends in a
    backslash, which Java 8 and later drop and Java 7 keeps.
    """

    buf = bytearray(_JAVA_LINE_BUFFER)
    # Whether a last line's terminator ends the file. The reader looks for the
    # end of the file after a terminator's first character, so it is not there
    # yet after the "\r" of a last "\r\n".
    ends_at_terminator = content.endswith((b"\n", b"\r")) and not content.endswith(
        b"\r\n"
    )
    length = read = 0
    backslash = appended = comment = False
    new_line = True  # Java 7 and 8: nothing of this logical line read yet
    for raw in _natural_lines(content):
        read += len(raw)
        terminated = raw[-1] in b"\r\n"
        line = raw.rstrip(b"\r\n") if terminated else raw
        text = line.lstrip(_BLANKS)
        if text:
            appended = False
            if (new_line if legacy else not length) and text[0] in b"#!":
                if not legacy:
                    continue  # Java 9 and later skip a comment whole
                # Java 7 and 8 write a comment's text and track its backslashes.
                comment = True
                text = text[1:]
            new_line = False
            end = length + len(text)
            while end >= len(buf):
                buf += bytes(len(buf))
            buf[length:end] = text
            length = end
            body = text.rstrip(b"\\")
            if body:
                backslash = (len(text) - len(body)) % 2 == 1
            elif len(text) % 2:
                backslash = not backslash
        elif terminated and not appended:
            continue  # a blank line is skipped whole
        else:
            appended = False
        if not terminated or (ends_at_terminator and read == len(content)):
            break  # the end of the file
        if comment or not length:
            comment = False
            new_line = True
            length = 0
        elif backslash:
            length -= 1
            backslash = False
            appended = True
        else:
            yield buf, length, length
            length = 0
            new_line = True
    if length and not comment:
        yield buf, length - backslash, length


def _java_property(buf: bytearray, length: int) -> tuple[str, str]:
    """``load0`` of Java 7, 8 or 11: the key and value of ``buf[:length]``."""

    split = _KEY_SEPARATOR.match(buf, 0, length)
    assert split is not None  # the pattern matches the empty key
    return _java_convert(buf, 0, split.end(1)), _java_convert(buf, split.end(), length)


def _java_convert(buf: bytearray, start: int, end: int) -> str:
    """``loadConvert`` of Java 7, 8 or 11 over ``buf[start:end]``.

    An escape cut off by *end* takes the rest of its characters from past it,
    as theirs does, and one that runs past the buffer, or a \\u escape without
    four hex digits, is :class:`_Refused`.
    """

    raw = bytes(buf[start:end])
    if b"\\" not in raw:
        return raw.decode("latin-1")  # no escape to resolve, cut off or not
    cut = _CUT_ESCAPE.search(raw)
    if cut is not None:
        if cut[1] is None:
            end += 1
            if end <= len(buf) and buf[end - 1] == ord("u"):
                end += 4
        else:
            end += 5 - len(cut[1])
        if end > len(buf):
            raise _Refused
        raw = bytes(buf[start:end])
    if _MALFORMED_ESCAPE.match(raw):
        raise _Refused
    return _load_convert(raw)


def _older_java_load(
    content: bytes, *, legacy: bool, keys: AbstractSet[str] | None
) -> tuple[dict[str, str], dict[str, str]]:
    """Return what ``Properties.load`` reads with the reader *legacy* picks.

    With it, Java 8's reading and then Java 7's; without it, Java 11's, which
    is the first (:func:`_older_java_lines`). Each key's last value, up to the
    line load throws on where it throws: the properties a server up to
    Minecraft 1.13.2 starts with then. Of *keys* only, unless that is ``None``
    (:func:`_older_java_readings`).
    """

    props: dict[str, str] = {}
    for buf, length, java7_length in _older_java_lines(content, legacy=legacy):
        if java7_length != length:  # the file's last line
            return (
                _with_line(props, buf, length, keys),
                _with_line(props, buf, java7_length, keys),
            )
        try:
            key, value = _java_property(buf, length)
        except _Refused:
            break
        if keys is None or key in keys:
            props[key] = value
    return props, props


def _with_line(
    props: dict[str, str],
    buf: bytearray,
    length: int,
    keys: AbstractSet[str] | None,
) -> dict[str, str]:
    """Return *props* with the property ``buf[:length]`` holds, unless load
    throws or its key is not one of *keys*."""

    try:
        key, value = _java_property(buf, length)
    except _Refused:
        return props
    if keys is not None and key not in keys:
        return props
    return {**props, key: value}


def _older_java_readings(
    content: bytes, parsed: dict[str, str], keys: AbstractSet[str] | None = None
) -> dict[int, dict[str, str]]:
    """Return what ``Properties.load`` of Java 7, 8 and 11 reads, by version.

    Each key's last value, as each reads *content* through an ``InputStream``,
    as a server before Minecraft 1.20 does, up to the line it throws on where
    it throws (:func:`_older_java_load`). *parsed* is each key's last value as
    :func:`_parse` reads *content*, which is theirs too where the file gives
    them no line to read otherwise.

    With *keys*, the readings hold those keys only, as *parsed* then should:
    the guard compares the platform's, and a reading of every key of a file of a new key
    per line can hold over 100 MiB.
    """

    readings = dict.fromkeys(_OLDER_JAVA_VERSIONS, parsed)
    if not _OLDER_JAVA_DIFFERS.search(content):
        return readings
    readings[8], readings[7] = _older_java_load(content, legacy=True, keys=keys)
    if _SHORT_UNICODE_ESCAPE.search(content):
        readings[11], _ = _older_java_load(content, legacy=False, keys=keys)
    return readings


def _older_java_changes(
    current: bytes,
    current_parsed: dict[str, str],
    incoming: bytes,
    incoming_parsed: dict[str, str],
    written: AbstractSet[str],
) -> set[str]:
    """Return the managed keys Java 7, 8 or 11 reads otherwise after the write.

    *current_parsed* and *incoming_parsed* are each managed key's last value
    as :func:`_parse` reads the files. A key each of them reads in *incoming*
    as :func:`_parse` reads it there is not a change: a write that makes them
    read a key as the API does repairs a file they throw on. Nor is one they
    read as they read it in *current*, unless the write sets or clears it
    (*written*): such a key must be read as the platform wrote it.
    """

    before = _older_java_readings(current, current_parsed, PLATFORM_MANAGED_KEYS)
    after = _older_java_readings(incoming, incoming_parsed, PLATFORM_MANAGED_KEYS)
    return {
        key
        for java in _OLDER_JAVA_VERSIONS
        for key in PLATFORM_MANAGED_KEYS
        if after[java].get(key) != incoming_parsed.get(key)
        and (key in written or after[java].get(key) != before[java].get(key))
    }


# The keys every start's seed has a line for: the Worker's seededKeys.
_SEEDED_KEYS = frozenset(
    {SERVER_PORT_KEY, _ENABLE_RCON_KEY, _RCON_PORT_KEY, _RCON_PASSWORD_KEY}
)

# The keys whose lines every start replaces with its seed's, dropping those the
# seed has no line for: the Worker's replacedKeys.
_REPLACED_KEYS = _SEEDED_KEYS | RESOURCE_PACK_KEYS


# A property that is lone backslashes only, the last of them at the end of the
# file: its logical line is empty.
_EMPTY_LOGICAL_LINE = re.compile(rb"(?:[ \t\f]*+\\(?:\r\n?+|\n))*+(?:[ \t\f]*+\\)?+\Z")


def _seeded_start(content: bytes, props: Iterable[_Property], seed: bytes) -> bytes:
    """Return *content* as a start with *seed* writes it, before the launch.

    A port of the Worker's ``javaproperties.ReplaceKeys``: the properties of the
    keys a start replaces (:data:`_REPLACED_KEYS`) dropped as :func:`_parse` reads
    them (*props*, read once), every other line kept, and *seed* before and after
    them. A last line left ending in a backslash is closed with an empty line, or
    with "=" where its logical line is empty. *seed* is the seed's lines of those
    keys only, each ending in a newline, as the Worker takes them from the seed:
    not the whole :func:`start_properties_seed`, whose ``sync-chunk-writes`` line
    it leaves out.
    """

    out = bytearray(seed)
    kept = 0
    empty_tail = False
    for prop in props:
        if prop.key in _REPLACED_KEYS:
            out += content[kept : prop.start]
            kept = prop.end
            empty_tail = False
        else:
            empty_tail = (
                prop.end == len(content)
                and _EMPTY_LOGICAL_LINE.match(content, prop.start) is not None
            )
    out += content[kept:]
    if not out.endswith(b"\n"):
        out += b"\n"
    if out[:-1].removesuffix(b"\r").endswith(b"\\"):
        out += b"=\n" if empty_tail else b"\n"
    return bytes(out + seed)


def _platform_managed_values(props: Iterable[_Property]) -> dict[str, list[str]]:
    """Return the values *props* gives each :data:`PLATFORM_MANAGED_KEYS` key.

    *props* are a file's properties (:func:`_properties`). Same lists
    :func:`_raw_values` returns per key, collected in ONE pass instead of one
    pass per key -- sixteen walks over the two files for a single comparison. A key the
    file never mentions is absent from the mapping rather than mapped to an empty list,
    which is why the caller reads it with a default.
    """

    values: dict[str, list[str]] = {}
    for prop in props:
        if prop.key in PLATFORM_MANAGED_KEYS:
            values.setdefault(prop.key, []).append(prop.value)
    return values


def _managed_values_and_start(
    content: bytes, seed: bytes | None
) -> tuple[dict[str, list[str]], bytes]:
    """Return :func:`_platform_managed_values` of *content* and, given *seed*,
    its :func:`_seeded_start`, else ``b""``: from one read of *content* that
    keeps no other property."""

    values: dict[str, list[str]] = {}

    def props() -> Iterator[_Property]:
        for prop in _properties(content):
            if prop.key in PLATFORM_MANAGED_KEYS:
                values.setdefault(prop.key, []).append(prop.value)
            yield prop

    if seed is None:
        for _ in props():
            pass
        return values, b""
    return values, _seeded_start(content, props(), seed)


def _last_values(values: dict[str, list[str]]) -> dict[str, str]:
    """Each key's last value of *values*: the one ``Properties.load`` keeps."""

    return {key: found[-1] for key, found in values.items()}


def changed_platform_managed_keys(
    current: bytes,
    incoming: bytes,
    *,
    at_rest: bool = False,
    seeded: bool = False,
    written: AbstractSet[str] = frozenset(),
    current_pack: ResourcePackProperties | None = None,
    incoming_pack: ResourcePackProperties | None = None,
    as_written: bool = False,
) -> list[str]:
    """Return the platform-managed keys *incoming* changes relative to *current*.

    The comparison is against the file's own current bytes, not against the DB:
    ``rcon.password`` has no other source of truth (it is never persisted in the
    DB -- the worker reads it here), and comparing against the DB would refuse a
    faithful edit of an already-drifted file. So the question this answers is
    exactly "does this write CHANGE a key the platform owns?".

    A key counts as changed when its live values differ in any way: an edited
    value, a removed or commented-out line, a line added where the file had none,
    or a second occurrence appended after an untouched first one. A resource-pack key
    the file does not hold is compared as the default the server reads for it, which
    the server writes at its first start (:data:`_READ_WHEN_ABSENT`). Returns the
    offending keys sorted, or an empty list when the write leaves them all alone.

    "Live" is decided by :func:`_parse`, i.e. exactly as ``Properties.load`` would:
    ``rcon.password:evil`` appended below an untouched ``rcon.password=...``, a
    whitespace separator, an escaped or ``\\uXXXX``-spelled key, a value continued
    over a backslash -- each is the change the server would read, so each is
    reported. Respelling a line without changing the value it parses to is not a
    change, because the server reads the same thing either way.
    A change only the Java 7, 8 or 11 of an older Minecraft reads, where its
    ``Properties.load`` reads a line otherwise than :func:`_parse` does or throws
    where :func:`_parse` reads on, is reported too (:func:`_older_java_readings`). Where
    it throws, it is the properties read before the throw that count: a server up to
    Minecraft 1.13.2 starts with them. They are compared on the file as a start with a
    seed leaves it (:func:`_seeded_start`), which is the file each start of a server
    with an assigned port (*seeded*) launches on, and without *seeded* on the file as
    written as well: such a server starts on that until a port is assigned to it. The
    modelled seed begins with the lines of the pack that start seeds, as the real seed
    does (:func:`start_properties_seed`): *current_pack* for the start *current* gets,
    the one assigned before the write, and *incoming_pack* for the start *incoming*
    gets, the one assigned after it. Those Javas hold the pack's lines in their line
    buffer when they read the file's lines after them, and an escape cut off at the end
    of a line can complete from them. ``None`` models a server with no pack. A
    change that leaves such a Java reading a key as :func:`_parse` reads it, or as it
    read it before the write, is not reported: a write that repairs a file it throws on
    is never refused, nor a faithful edit of a file it already reads otherwise.

    Never decodes as UTF-8: a ``server.properties`` is not required to be valid
    UTF-8 (a latin-1 ``motd`` is ordinary), and a guard that raised on one would
    turn an otherwise-fine write into a 500. The latin-1 decode behind the parse is
    byte-preserving, so two DIFFERENT invalid sequences stay different values.

    *current* must be the copy the write actually lands on -- the authoritative
    Storage copy at rest, the worker's live working set while running. Those two
    diverge in these very keys (Minecraft's boot rewrite fills in defaults the
    seeded file omits), so comparing against the wrong one refuses honest edits.

    With *at_rest* (the Storage copy), ``rcon.password`` is not compared. Every
    start writes a fresh one over it, so a password at rest is
    never the one a server runs with, and every copy retained before the last
    start holds an older one. A running server's password is the one the worker
    dials with, so the comparison against the live working set keeps it. So does
    the comparison of the file as a start leaves it, where a password Java 7, 8
    or 11 reads over the seed's is the one the server runs with.

    Byte-identical files change nothing and are not parsed at all: the parse is
    a pure function of the bytes, so it could only read the same values twice
    -- two full parses, at the edit size limit, for a save that changed nothing.

    Every other read keeps only what is compared: the platform keys' values,
    and the files as a start leaves them. Each file is read a property at a time, and
    once for both: kept whole, the readings of two crafted 4 MiB files take over 1 GiB.

    *written* is for the platform's own writes, a settings edit or a
    resource-pack change: the keys it sets or clears in
    *incoming*. Those keys change by design, so their values are not compared.
    Instead each Java 7, 8 and 11 must read them as :func:`_parse` does, the
    value the platform wrote or none, in the same files as above, whatever it
    read before the write. Such a write may leave the file as it was, so
    byte-identical files are read then too. With *as_written*, they must read them
    so in *incoming* as written as well, *seeded* or not: a resource-pack door
    verifies the file it leaves, as well as the file a start makes of it.
    """

    if current == incoming and not written:
        return []
    current_seed = incoming_seed = None
    if _OLDER_JAVA_DIFFERS.search(current) or _OLDER_JAVA_DIFFERS.search(incoming):
        # The seed a start renders: the pack's lines byte for byte, then the port
        # and RCON lines, with a fresh password for its port as well:
        # values no line of the file can name, so none can pass for the seed's.
        # Java 7, 8 and 11 complete an escape cut off at the end of a line from
        # the password line left in their line buffer, where no character of a
        # password completes one, so they read the same keys whatever it is.
        password = new_rcon_password()
        rcon = set_rcon_properties(
            _set_property(b"", SERVER_PORT_KEY, password), password=password
        )
        current_seed = _resource_pack_seed_lines(current_pack) + rcon
        incoming_seed = _resource_pack_seed_lines(incoming_pack) + rcon
    current_values, current_start = _managed_values_and_start(current, current_seed)
    incoming_values, incoming_start = _managed_values_and_start(incoming, incoming_seed)
    changed = {
        key
        for key in PLATFORM_MANAGED_KEYS - written
        if current_values.get(key, _READ_WHEN_ABSENT.get(key, []))
        != incoming_values.get(key, _READ_WHEN_ABSENT.get(key, []))
    }
    started: set[str] = set()
    if incoming_seed is not None:
        if not seeded:
            changed |= _older_java_changes(
                current,
                _last_values(current_values),
                incoming,
                _last_values(incoming_values),
                written,
            )
        elif as_written:
            parsed = _last_values(incoming_values)
            after = _older_java_readings(incoming, parsed, PLATFORM_MANAGED_KEYS)
            changed |= {
                key
                for java in _OLDER_JAVA_VERSIONS
                for key in written
                if after[java].get(key) != parsed.get(key)
            }
        started = _older_java_changes(
            current_start,
            _last_values(_platform_managed_values(_properties(current_start))),
            incoming_start,
            _last_values(_platform_managed_values(_properties(incoming_start))),
            written,
        )
    if at_rest:
        changed.discard(_RCON_PASSWORD_KEY)
    return sorted(changed | started)


_RELEASE_VERSION = re.compile(
    r"([0-9]+)\.([0-9]+)(?:\.[0-9]+)?(?:[-_](?:pre|rc)[0-9]+)?"
)


def reads_properties_as_utf8(mc_version: str) -> bool:
    """Return whether a server of *mc_version* reads the file as UTF-8 first.

    From Minecraft 1.20 it does, falling back to latin-1 for the whole file when
    it is not valid UTF-8; before 1.20 it reads latin-1 only (see
    :func:`_escape_char`). A pre-release or release candidate is taken as the
    release it precedes: ``1.13-pre7`` as 1.13, ``1.20-pre1`` as
    1.20. Paper and Forge list such versions. Any other version that is not a
    release, such as a snapshot, or an empty one is taken as the latest. The
    webui's ``readsServerPropertiesAsUtf8`` (``webui/src/mcVersion.ts``) picks the
    file editor's charset by the same rule; ``webui/src/serverPropertiesUtf8.json``
    lists the answers both are tested against.
    """

    match = _RELEASE_VERSION.fullmatch(mc_version)
    if match is None:
        return True
    major, minor = int(match[1]), int(match[2])
    return major > 1 or (major == 1 and minor >= 20)


def same_properties(first: bytes, second: bytes, *, utf8: bool) -> bool:
    """Return whether a server reads the same properties from both files.

    Every value of every key, read by :func:`_parse` as ``Properties.load``
    reads it. So two files that differ only in how they spell a line compare
    equal: a separator, an escape, a comment, or the final newline. Minecraft
    writes the file back in its own spelling, which escapes a ``:`` or ``=``
    anywhere in a value where this module escapes only a leading one, so a byte
    comparison would see a change the server does not read.

    *utf8* is how the server decodes the file
    (:func:`reads_properties_as_utf8`). With it, a file that is valid UTF-8 is
    read as UTF-8, so a raw UTF-8 value equals the escape this module writes
    for it. Without it, or for a file that is not valid UTF-8, the file is read
    as latin-1, and the raw bytes of a non-ASCII character read as other
    characters than its escape. A value the server itself rewrites, such as
    ``True`` written back as ``true``, still compares as changed.
    """

    if first == second:
        return True
    return _reading(first, utf8=utf8) == _reading(second, utf8=utf8)


def read_values(content: bytes, *, utf8: bool) -> dict[str, str]:
    """The value of every key in *content*, as the server reads it: escapes and
    continuation lines resolved, and the last of a key set more than once."""

    return _last_values(_reading(content, utf8=utf8))


def _reading(content: bytes, *, utf8: bool) -> dict[str, list[str]]:
    """Every value of every key in *content*, decoded as the server decodes it.

    The UTF-8 reading spells each non-ASCII character as the ``\\u`` escape
    :func:`_escape_char` writes for it, so the latin-1 parse reads the
    character the escape stands for.
    """

    if utf8:
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            content = "".join(
                char if char.isascii() else _escape_char(char) for char in text
            ).encode("ascii")
    found: dict[str, list[str]] = {}
    for prop in _parse(content):
        found.setdefault(prop.key, []).append(prop.value)
    return found


@dataclass(frozen=True)
class ResourcePackProperties:
    """The DB-owned resource-pack values for a server.

    Built from the server's assignment row (and the pack it points at) by the
    caller; ``None`` in place of one of these means the server has no pack
    assigned, so the keys are cleared instead.
    """

    url: str
    sha1: str
    require: bool
    prompt: str | None


def apply_platform_properties(
    content: bytes,
    *,
    game_port: int | None,
    rcon_password: str,
    resource_pack: ResourcePackProperties | None,
) -> bytes:
    """Return ``content`` with EVERY :data:`PLATFORM_MANAGED_KEYS` key re-applied.

    The one place that turns "what the DB says about this server" into the
    platform's half of a ``server.properties``. Import and restore both republish
    a file that came from somewhere else -- an export archive, a backup taken
    before a re-port -- so without this the archive's ``server-port`` becomes the
    server's real bind port while the DB keeps the port the rest of the system
    trusts, and hydrate copies the disagreement forever.

    Per key:

    - ``server-port`` becomes ``game_port``. A ``None`` ``game_port`` (a row written
      outside the API, DEPLOYMENT.md Section 7) owns nothing, so the file's own value is
      left alone rather than replaced by a guess.
    - The RCON triple goes through :func:`set_rcon_properties`: ``enable-rcon`` and
      ``rcon.port`` are enforced, while a non-empty ``rcon.password`` already in
      *content* is preserved until the server's next start writes a fresh
      one, and ``rcon_password`` only fills in a missing or empty
      one.
    - The resource-pack keys come from the assignment: ``None`` clears all four
      (the server has no pack), and a ``prompt`` of ``None`` removes just the
      prompt key, since "no prompt" is what the assignment row then says.

    Those decisions are read off ONE :func:`_parse` and applied in ONE pass, since not
    every call site is behind ``asyncio.to_thread``.

    An append ends a dangling continuation before it writes (:func:`_rewrite`), so the
    file's last logical line cannot swallow an appended one.
    """

    props = _parse(content)
    values: dict[str, str] = {}
    if game_port is not None:
        values[SERVER_PORT_KEY] = str(game_port)
    values[_ENABLE_RCON_KEY] = "true"
    values[_RCON_PORT_KEY] = str(RCON_PORT)
    passwords = [prop.value for prop in props if prop.key == _RCON_PASSWORD_KEY]
    if not (passwords and passwords[-1]):
        values[_RCON_PASSWORD_KEY] = rcon_password
    cleared: AbstractSet[str] = frozenset()
    if resource_pack is None:
        cleared = RESOURCE_PACK_KEYS
    else:
        values[_RESOURCE_PACK_KEY] = resource_pack.url
        values[_RESOURCE_PACK_SHA1_KEY] = resource_pack.sha1
        values[_REQUIRE_RESOURCE_PACK_KEY] = (
            "true" if resource_pack.require else "false"
        )
        if resource_pack.prompt is None:
            cleared = frozenset({_RESOURCE_PACK_PROMPT_KEY})
        else:
            values[_RESOURCE_PACK_PROMPT_KEY] = _prompt_component(resource_pack.prompt)
    return _normalize(_rewrite(content, props, values, cleared))


def platform_properties_fit(
    content: bytes,
    *,
    game_port: int | None,
    rcon_password: str,
    resource_pack: ResourcePackProperties | None,
) -> bool:
    """Whether :func:`apply_platform_properties` makes ``content`` a file of at
    most :data:`MAX_SERVER_PROPERTIES_BYTES` (4 MiB), the most the Worker reads
    and writes at start, both as published and once a start has applied its
    seed to it.

    The keys can grow a file: a line the file lacks is appended, and a value is
    rewritten at its own width. The start's seed grows it again: it writes its
    port and RCON lines, with a fresh 43-character password, and a server with a
    pack's resource-pack lines, both before and after the file's other lines
    (:func:`_size_after_start_seed`). So a file
    near 4 MiB can pass the
    keys and leave a server that cannot start. A restore and an import ask
    this with the values they will apply, before anything is published, and
    refuse a file that does not fit. The size is measured on the result, not
    estimated.
    """

    applied = apply_platform_properties(
        content,
        game_port=game_port,
        rcon_password=rcon_password,
        resource_pack=resource_pack,
    )
    return properties_fit(applied, game_port=game_port)


def properties_fit(content: bytes, *, game_port: int | None) -> bool:
    """Whether ``content``, the ``server.properties`` a path writes for a
    server on ``game_port``, is at most :data:`MAX_SERVER_PROPERTIES_BYTES`
    (4 MiB) both as written and once a start has applied its seed to it
    (:func:`_size_after_start_seed`).

    The measure :func:`platform_properties_fit` applies to the keys a restore
    and an import write. A path that writes a file of its own (a resource-pack
    assign or unassign, a settings change, a file edit) asks it of that file,
    before anything is committed.
    """

    started = _size_after_start_seed(content, game_port=game_port)
    return max(len(content), started) <= MAX_SERVER_PROPERTIES_BYTES


def _size_after_start_seed(content: bytes, *, game_port: int | None) -> int:
    """The size ``content`` has once a start of a server on ``game_port`` has
    applied its seed to it.

    Each start sends :func:`start_properties_seed` with a fresh password, and
    the Worker writes it over the file as ``javaproperties.ReplaceKeys`` does
    (:func:`_seeded_start`): the seed's lines for the keys it replaces, the file
    without any logical line that sets one of those keys, however spelled or
    repeated, and the seed's lines again. A server with no game port is sent no
    seed.

    The seed of a server with a pack has the pack's lines, whose values are not
    known here. The file's own last value of each resource-pack key stands in
    for the seed's line of it. For a server with a pack whose file holds what
    its assignment says, the two differ only once the public base URL has
    changed since the file was written. A server with no pack whose file holds
    the empty resource-pack lines the server writes at its first start is
    measured with those lines twice where the start drops them.
    """

    if game_port is None:
        return len(content)
    seed = new_server_properties(game_port=game_port, rcon_password=new_rcon_password())
    lines = b"".join(
        seed[prop.start : prop.end] for prop in _parse(seed) if prop.key in _SEEDED_KEYS
    )
    # Measured in the one read of the file, which drops its resource-pack lines
    # as every start does, then grown by two copies of the stand-ins.
    packs: dict[str, str] = {}

    def props() -> Iterator[_Property]:
        for prop in _properties(content):
            if prop.key in RESOURCE_PACK_KEYS:
                packs[prop.key] = prop.value
            yield prop

    size = len(_seeded_start(content, props(), lines))
    stand_ins = sum(len(_set_property(b"", key, value)) for key, value in packs.items())
    return size + 2 * stand_ins


def clear_resource_pack_properties(content: bytes) -> bytes:
    """Return ``content`` with the 4 resource pack keys removed.

    Removes ``resource-pack``, ``resource-pack-sha1``, ``require-resource-pack``,
    and ``resource-pack-prompt`` entirely -- every occurrence of each, in whatever
    spelling, so an untrusted archive's ``resource-pack:http://...`` cannot survive
    the clear that import and restore run. Other lines and
    their order are preserved; the result ends with a single trailing newline.
    """

    return _normalize(_rewrite(content, _parse(content), {}, RESOURCE_PACK_KEYS))


def eula_accepted(content: bytes) -> bool:
    """Return whether the server reads *content*, its ``eula.txt``, as accepted.

    ``eula.txt`` is a Java ``.properties`` file too. The server's ``Eula`` class
    reads it with ``Properties.load(InputStream)`` and accepts when
    ``Boolean.parseBoolean(getProperty("eula", "false"))`` holds, so this reads
    the ``eula`` key as :func:`_parse` does and accepts its last value only when
    it is ``true`` in any letter case. A ``#eula=true`` comment does not count,
    ``eula = true`` and ``eula:true`` do, and a value with a trailing blank does
    not.
    """

    value = _get_property(content, "eula")
    return value is not None and value.lower() == "true"
