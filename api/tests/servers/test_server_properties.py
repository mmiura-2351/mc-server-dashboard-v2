"""Tests for the ``server.properties`` server-port rewrite (issue #311)."""

from __future__ import annotations

import json
import random
import shutil
import subprocess
import tracemalloc
from collections.abc import Callable
from pathlib import Path

import pytest

from mc_server_dashboard_api.servers.domain import server_properties
from mc_server_dashboard_api.servers.domain.server_properties import (
    PLATFORM_MANAGED_KEYS,
    RCON_PORT,
    ResourcePackProperties,
    _get_property,
    _parse,
    _raw_values,
    apply_overrides,
    apply_platform_properties,
    changed_platform_managed_keys,
    clear_resource_pack_properties,
    reads_properties_as_utf8,
    remove_keys,
    set_rcon_properties,
    set_resource_pack_properties,
    set_server_port,
)


def test_replaces_existing_server_port_line() -> None:
    content = b"motd=hi\nserver-port=25565\nmax-players=20\n"
    assert set_server_port(content, 25570) == (
        b"motd=hi\nserver-port=25570\nmax-players=20\n"
    )


def test_appends_when_no_server_port_line() -> None:
    content = b"motd=hi\nmax-players=20\n"
    assert set_server_port(content, 25570) == (
        b"motd=hi\nmax-players=20\nserver-port=25570\n"
    )


def test_empty_content_yields_only_the_port_line() -> None:
    assert set_server_port(b"", 25570) == b"server-port=25570\n"


def test_preserves_other_lines_and_order() -> None:
    content = b"#comment\nlevel-name=world\nserver-port=25565\nenable-rcon=true\n"
    assert set_server_port(content, 30000) == (
        b"#comment\nlevel-name=world\nserver-port=30000\nenable-rcon=true\n"
    )


def test_ignores_commented_server_port_line() -> None:
    # A commented-out server-port is not the live key; the real one is appended.
    content = b"#server-port=11111\nmotd=hi\n"
    assert set_server_port(content, 25570) == (
        b"#server-port=11111\nmotd=hi\nserver-port=25570\n"
    )


def test_rewrites_the_first_port_line_and_drops_the_rest() -> None:
    # Java's Properties.load is last-occurrence-wins, so leaving a second line
    # behind would hand the server a port the platform did not choose (#2811).
    content = b"server-port=1\nserver-port=2\n"
    assert set_server_port(content, 9) == b"server-port=9\n"


def test_no_trailing_newline_input_appends_without_adding_blank_line() -> None:
    content = b"motd=hi"
    # The file had no trailing newline; the append still lands on its own line and
    # a trailing newline is added (matching the seeded-file convention).
    assert set_server_port(content, 25570) == b"motd=hi\nserver-port=25570\n"


# --- RCON enforcement (issue #335) -----------------------------------------


def test_set_rcon_appends_all_keys_to_empty_content() -> None:
    out = set_rcon_properties(b"", password="s3cret")
    assert out == (
        f"enable-rcon=true\nrcon.port={RCON_PORT}\nrcon.password=s3cret\n".encode()
    )


def test_set_rcon_overwrites_disabled_enable_and_port() -> None:
    content = b"enable-rcon=false\nrcon.port=1234\nmotd=hi\n"
    out = set_rcon_properties(content, password="s3cret")
    assert out == (
        f"enable-rcon=true\nrcon.port={RCON_PORT}\nmotd=hi\nrcon.password=s3cret\n".encode()
    )


def test_set_rcon_preserves_existing_non_empty_password() -> None:
    content = b"enable-rcon=false\nrcon.password=known\nrcon.port=1234\n"
    out = set_rcon_properties(content, password="generated")
    # The non-empty existing password is preserved; enable/port are enforced.
    assert out == (
        f"enable-rcon=true\nrcon.password=known\nrcon.port={RCON_PORT}\n".encode()
    )


def test_set_rcon_fills_empty_existing_password() -> None:
    content = b"enable-rcon=false\nrcon.password=\nrcon.port=1234\n"
    out = set_rcon_properties(content, password="generated")
    assert out == (
        f"enable-rcon=true\nrcon.password=generated\nrcon.port={RCON_PORT}\n".encode()
    )


def test_set_rcon_preserves_other_lines_and_order() -> None:
    content = b"#comment\nlevel-name=world\nserver-port=25565\n"
    out = set_rcon_properties(content, password="s3cret")
    assert out == (
        b"#comment\nlevel-name=world\nserver-port=25565\n"
        + f"enable-rcon=true\nrcon.port={RCON_PORT}\nrcon.password=s3cret\n".encode()
    )


# --- resource pack properties (issue #1177) ----------------------------------

_RP_URL = "https://example.com/api/public/resource-packs/abc/pack.zip"
_RP_SHA1 = "da39a3ee5e6b4b0d3255bfef95601890afd80709"


def test_set_resource_pack_appends_all_keys_to_empty_content() -> None:
    out = set_resource_pack_properties(b"", url=_RP_URL, sha1=_RP_SHA1)
    assert (
        out
        == (
            f"resource-pack={_RP_URL}\n"
            f"resource-pack-sha1={_RP_SHA1}\n"
            f"require-resource-pack=false\n"
        ).encode()
    )


def test_set_resource_pack_with_require_true() -> None:
    out = set_resource_pack_properties(b"", url=_RP_URL, sha1=_RP_SHA1, require=True)
    assert b"require-resource-pack=true\n" in out


def test_set_resource_pack_with_prompt() -> None:
    out = set_resource_pack_properties(
        b"", url=_RP_URL, sha1=_RP_SHA1, prompt="Install this pack"
    )
    assert b"resource-pack-prompt=Install this pack\n" in out


def test_set_resource_pack_without_prompt_preserves_existing() -> None:
    content = b"resource-pack-prompt=Old prompt\nmotd=hi\n"
    out = set_resource_pack_properties(content, url=_RP_URL, sha1=_RP_SHA1)
    # prompt=None leaves the existing prompt line untouched
    assert b"resource-pack-prompt=Old prompt\n" in out


def test_set_resource_pack_replaces_existing_keys() -> None:
    content = (
        b"resource-pack=old-url\n"
        b"resource-pack-sha1=old-sha\n"
        b"require-resource-pack=true\n"
        b"motd=hi\n"
    )
    out = set_resource_pack_properties(
        content, url=_RP_URL, sha1=_RP_SHA1, require=False
    )
    assert (
        out
        == (
            f"resource-pack={_RP_URL}\n"
            f"resource-pack-sha1={_RP_SHA1}\n"
            f"require-resource-pack=false\n"
            f"motd=hi\n"
        ).encode()
    )


def test_set_resource_pack_preserves_other_lines() -> None:
    content = b"#comment\nserver-port=25565\nlevel-name=world\n"
    out = set_resource_pack_properties(content, url=_RP_URL, sha1=_RP_SHA1)
    assert out.startswith(b"#comment\nserver-port=25565\nlevel-name=world\n")


def test_clear_resource_pack_removes_all_four_keys() -> None:
    content = (
        b"motd=hi\n"
        b"resource-pack=some-url\n"
        b"resource-pack-sha1=some-sha\n"
        b"require-resource-pack=true\n"
        b"resource-pack-prompt=Hi there\n"
        b"max-players=20\n"
    )
    out = clear_resource_pack_properties(content)
    assert out == b"motd=hi\nmax-players=20\n"


def test_clear_resource_pack_on_empty_content() -> None:
    out = clear_resource_pack_properties(b"")
    assert out == b"\n"


def test_clear_resource_pack_preserves_other_lines() -> None:
    content = b"motd=hi\nserver-port=25565\n"
    out = clear_resource_pack_properties(content)
    assert out == b"motd=hi\nserver-port=25565\n"


def test_clear_resource_pack_ignores_commented_keys() -> None:
    content = b"#resource-pack=url\nresource-pack=real-url\nmotd=hi\n"
    out = clear_resource_pack_properties(content)
    assert out == b"#resource-pack=url\nmotd=hi\n"


# --- apply_overrides (issue #1209) -------------------------------------------


def test_apply_overrides_appends_new_keys_to_empty_content() -> None:
    out = apply_overrides(b"", {"motd": "Hello World", "pvp": "true"})
    assert out == b"motd=Hello World\npvp=true\n"


def test_apply_overrides_rewrites_existing_keys_in_place() -> None:
    content = b"motd=old\nmax-players=20\n"
    out = apply_overrides(content, {"motd": "new"})
    assert out == b"motd=new\nmax-players=20\n"


def test_apply_overrides_mixes_rewrite_and_append() -> None:
    content = b"motd=old\n"
    out = apply_overrides(content, {"motd": "new", "pvp": "false"})
    assert out == b"motd=new\npvp=false\n"


def test_apply_overrides_preserves_other_lines() -> None:
    content = b"#comment\nserver-port=25565\nmotd=hi\n"
    out = apply_overrides(content, {"motd": "bye"})
    assert out == b"#comment\nserver-port=25565\nmotd=bye\n"


def test_apply_overrides_empty_dict_is_noop() -> None:
    content = b"motd=hi\n"
    assert apply_overrides(content, {}) == b"motd=hi\n"


# --- write-side escaping (issue #2819) ----------------------------------------


def test_apply_overrides_escapes_a_newline_in_a_value() -> None:
    # The injection #2819 names: an unescaped newline in an override value ends
    # the line, so the rest of the value becomes property lines of its own --
    # below the platform's own rcon.password, which is the one Java then reads.
    content = b"rcon.password=tok\nmotd=hi\n"
    out = apply_overrides(content, {"motd": "hi\nrcon.password=evil"})
    assert _get_property(out, "motd") == "hi\nrcon.password=evil"
    assert _raw_values(out, "rcon.password") == ["tok"]


def test_apply_overrides_writes_the_escaped_spelling() -> None:
    # The written line, pinned: one logical line carrying the escape, not two.
    assert apply_overrides(b"", {"motd": "a\nb"}) == rb"motd=a\nb" + b"\n"


def test_apply_overrides_escapes_a_trailing_backslash_in_a_value() -> None:
    # An odd trailing backslash run continues the logical line, so an unescaped
    # one would swallow the next property line into the value.
    content = b"motd=hi\nmax-players=20\n"
    out = apply_overrides(content, {"motd": "C:\\path\\"})
    assert _get_property(out, "motd") == "C:\\path\\"
    assert _get_property(out, "max-players") == "20"


@pytest.mark.parametrize(
    "value",
    [
        "=x",
        ":x",
        "#x",
        "!x",
        " x",
        "  x",
        "\tx",
        "\fx",
        "a\rb",
        "a\tb",
        "a\\b",
        "",
    ],
)
def test_apply_overrides_values_round_trip_through_a_java_parse(value: str) -> None:
    out = apply_overrides(b"motd=old\nmax-players=20\n", {"motd": value})
    assert _get_property(out, "motd") == value
    assert _get_property(out, "max-players") == "20"


@pytest.mark.parametrize("key", ["a=b", "a:b", "a b", "#a", "!a", "a\\b", "a\nb", "日"])
def test_apply_overrides_keys_round_trip_through_a_java_parse(key: str) -> None:
    out = apply_overrides(b"motd=hi\n", {key: "v"})
    assert _get_property(out, key) == "v"
    assert _get_property(out, "motd") == "hi"


@pytest.mark.parametrize("key", sorted(PLATFORM_MANAGED_KEYS))
def test_no_override_value_can_add_a_platform_managed_key(key: str) -> None:
    # The acceptance criterion of #2819: whatever the value carries, the guard's
    # own reading of the platform's keys is untouched by the write.
    current = apply_platform_properties(
        b"",
        game_port=25565,
        rcon_password="tok",
        resource_pack=ResourcePackProperties(
            url="https://example.test/pack.zip",
            sha1="a" * 40,
            require=True,
            prompt="Use it",
        ),
    )
    out = apply_overrides(current, {"motd": f"hi\n{key}=evil"})
    assert changed_platform_managed_keys(current, out) == []


def test_apply_overrides_leaves_an_ordinary_value_readable() -> None:
    # Only what Java would misread is escaped: a non-leading ``:`` is literal in
    # a value, so a URL keeps the spelling an operator reading the file expects.
    out = apply_overrides(b"", {"resource-pack": "https://example.test/pack.zip"})
    assert out == b"resource-pack=https://example.test/pack.zip\n"


# --- write-side encoding (issue #2820) ----------------------------------------


def test_resource_pack_prompt_round_trips_a_non_latin1_value() -> None:
    # The case #2820 names: a Japanese prompt encoded UTF-8 into a file a pre-1.20
    # server reads as latin-1 reached it mojibaked.
    out = set_resource_pack_properties(
        b"", url=_RP_URL, sha1=_RP_SHA1, prompt="リソースパック"
    )
    assert _get_property(out, "resource-pack-prompt") == "リソースパック"


def test_a_non_latin1_value_is_written_as_unicode_escapes() -> None:
    # The spelling java.util.Properties.store emits, pinned: the written line
    # stays pure ASCII and the escape is what carries the code point.
    assert apply_overrides(b"", {"motd": "日本"}) == rb"motd=\u65E5\u672C" + b"\n"


def test_a_latin1_value_is_written_as_a_unicode_escape() -> None:
    # Properties.store's threshold, not "whatever latin-1 can hold": a raw 0xE9
    # byte is the right e-acute to a latin-1 reader alone, while the escape is
    # the right one to every reader of the file.
    out = apply_overrides(b"", {"motd": "café"})
    assert out == rb"motd=caf\u00E9" + b"\n"
    assert _get_property(out, "motd") == "café"


def test_a_written_line_carries_no_non_ascii_byte() -> None:
    # What makes a platform write right for every reader: raw UTF-8 bytes reach a
    # pre-1.20 server as mojibake (#2820), and a raw latin-1 byte in an otherwise
    # UTF-8 file tips a 1.20+ server -- and the webui editor, by the same rule --
    # into reading the whole file as latin-1 (#2851). Pure ASCII reads the same
    # in either charset.
    out = set_resource_pack_properties(
        b"", url=_RP_URL, sha1=_RP_SHA1, prompt="Télécharge パック"
    )
    assert out.isascii()


def test_an_astral_value_is_written_as_a_surrogate_pair() -> None:
    # Above the BMP, Properties.store emits one escape per UTF-16 unit; a single
    # five-digit escape would read back as four digits plus a stray literal.
    # _load_convert pairs the two halves back into the character, as
    # Properties.load does, so the write round-trips (issue #3120).
    out = apply_overrides(b"", {"motd": "\U0001f600"})
    assert out == rb"motd=\uD83D\uDE00" + b"\n"
    assert _get_property(out, "motd") == "\U0001f600"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(rb"\uD83D\uDE00", "\U0001f600", id="a pair is one character"),
        pytest.param(rb"\uD83D\uDE00x", "\U0001f600x", id="text after a pair is kept"),
        pytest.param(rb"x\uD83D\uDE00", "x\U0001f600", id="text before a pair is kept"),
        pytest.param(
            rb"\uD83D\uDE00\uD83D\uDE01",
            "\U0001f600\U0001f601",
            id="two pairs in a row",
        ),
        pytest.param(
            rb"\uD83D\u0041",
            "\ud83dA",
            id="a high half followed by a BMP escape is not a pair",
        ),
        pytest.param(
            rb"\uD83D\uD83D\uDE00",
            "\ud83d\U0001f600",
            id="a high half followed by another high half is not a pair",
        ),
        pytest.param(
            rb"\uD83Dx",
            "\ud83dx",
            id="a high half followed by literal text is not a pair",
        ),
        pytest.param(
            rb"\uD83D",
            "\ud83d",
            id="a high half at the end of the value is not a pair",
        ),
        pytest.param(rb"\uDE00", "\ude00", id="a lone low half is not a pair"),
        pytest.param(
            rb"\uDE00\uD83D",
            "\ude00\ud83d",
            id="a low half followed by a high half is not a pair",
        ),
    ],
)
def test_surrogate_escapes_are_paired_only_when_adjacent(
    value: bytes, expected: str
) -> None:
    # A high-surrogate escape IMMEDIATELY followed by a low-surrogate one is the
    # pair Properties.store writes a supplementary character as, so it reads back
    # as that character (issue #3120). Anything else keeps the lone surrogate a
    # Java string holds -- a Python string carries one too, so nothing collapses
    # and the decode stays injective. The Worker's reader gives U+FFFD there
    # instead (a Go string cannot hold a lone UTF-16 unit), which is why these
    # cases live here rather than in PARITY_CASES.
    assert _get_property(b"motd=" + value + b"\n", "motd") == expected


def test_a_lone_surrogate_value_round_trips_without_raising() -> None:
    # An unpaired surrogate is outside printable ASCII too, so it is written as
    # the escape Properties.store emits, instead of reaching a strict encoder.
    out = apply_overrides(b"", {"motd": "\ud800"})
    assert out == rb"motd=\uD800" + b"\n"
    assert _get_property(out, "motd") == "\ud800"


def test_ascii_platform_writes_are_byte_identical() -> None:
    # #2820 changes the encoding, not the spelling: a platform-written value in
    # printable ASCII -- 0x20-0x7E, plus the characters _ESCAPES already spelled
    # as escapes -- lands as exactly the bytes it did before. Outside that set
    # the spelling does change, to the \uXXXX escape Properties.store emits, which
    # Java reads identically.
    out = apply_platform_properties(
        b"",
        game_port=25565,
        rcon_password="tok",
        resource_pack=ResourcePackProperties(
            url=_RP_URL, sha1=_RP_SHA1, require=True, prompt="Use this pack"
        ),
    )
    assert out == (
        f"server-port=25565\n"
        f"enable-rcon=true\n"
        f"rcon.port={RCON_PORT}\n"
        f"rcon.password=tok\n"
        f"resource-pack={_RP_URL}\n"
        f"resource-pack-sha1={_RP_SHA1}\n"
        f"require-resource-pack=true\n"
        f"resource-pack-prompt=Use this pack\n"
    ).encode("ascii")


# --- the charset of a server's version (issue #4276) ---------------------------

# The Web UI's ``readsServerPropertiesAsUtf8`` (mcVersion.ts) is tested against
# the same table.
_PROPERTIES_UTF8 = json.loads(
    (
        Path(__file__).resolve().parents[3]
        / "webui"
        / "src"
        / "serverPropertiesUtf8.json"
    ).read_text()
)["rows"]


@pytest.mark.parametrize(
    ("version", "utf8"),
    [(row["version"], row["utf8"]) for row in _PROPERTIES_UTF8],
)
def test_reads_properties_as_utf8_by_the_servers_version(
    version: str, utf8: bool
) -> None:
    assert reads_properties_as_utf8(version) is utf8


# --- remove_keys (issue #1242) ------------------------------------------------


def test_remove_keys_deletes_matching_lines() -> None:
    content = b"motd=hi\npvp=true\nmax-players=20\n"
    out = remove_keys(content, {"pvp"})
    assert out == b"motd=hi\nmax-players=20\n"


def test_remove_keys_preserves_other_lines_and_comments() -> None:
    content = b"#comment\nserver-port=25565\nmotd=hi\npvp=true\n"
    out = remove_keys(content, {"motd"})
    assert out == b"#comment\nserver-port=25565\npvp=true\n"


def test_remove_keys_multiple_keys() -> None:
    content = b"motd=hi\npvp=true\nmax-players=20\n"
    out = remove_keys(content, {"motd", "max-players"})
    assert out == b"pvp=true\n"


def test_remove_keys_absent_key_is_noop() -> None:
    content = b"motd=hi\n"
    out = remove_keys(content, {"pvp"})
    assert out == b"motd=hi\n"


def test_remove_keys_empty_set_is_noop() -> None:
    content = b"motd=hi\n"
    out = remove_keys(content, set())
    assert out == b"motd=hi\n"


# --- platform-managed keys (issue #2623) --------------------------------------


def test_platform_managed_keys_covers_the_port_and_rcon_keys() -> None:
    # The keys the platform owns: the tracked bind port (#311) and the RCON
    # triple the worker reaches the server with (#335).
    assert {
        "server-port",
        "enable-rcon",
        "rcon.port",
        "rcon.password",
    } <= PLATFORM_MANAGED_KEYS


def test_platform_managed_keys_covers_the_resource_pack_keys() -> None:
    # Written by set_resource_pack_properties / clear_resource_pack_properties
    # from the assignment row (#1177, #1253), so they are platform-owned too.
    assert {
        "resource-pack",
        "resource-pack-sha1",
        "require-resource-pack",
        "resource-pack-prompt",
    } <= PLATFORM_MANAGED_KEYS


def test_sync_chunk_writes_is_not_platform_managed() -> None:
    # A new server's sync-chunk-writes=false is a default the user may change
    # (issue #3443), not a value the platform needs in order to work.
    assert "sync-chunk-writes" not in PLATFORM_MANAGED_KEYS


def test_unchanged_platform_keys_report_no_change() -> None:
    current = b"server-port=25565\nrcon.password=tok\nmotd=hi\n"
    incoming = b"server-port=25565\nrcon.password=tok\nmotd=bye\n"
    assert changed_platform_managed_keys(current, incoming) == []


def test_byte_identical_files_report_no_change_without_parsing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Issue #3406: the parse is deterministic, so identical bytes cannot give a
    # key two different value lists. A save of an unchanged file -- the size
    # limit's worth of it included -- costs a byte compare, not two parses.
    def no_parse(content: bytes) -> list[object]:
        raise AssertionError("parsed")

    monkeypatch.setattr(server_properties, "_properties", no_parse)
    content = b"server-port=25565\nrcon.password=tok\n"
    assert changed_platform_managed_keys(content, bytes(content)) == []


def test_changed_platform_key_is_reported() -> None:
    current = b"server-port=25565\nrcon.password=tok\n"
    incoming = b"server-port=25999\nrcon.password=tok\n"
    assert changed_platform_managed_keys(current, incoming) == ["server-port"]


def test_removed_platform_key_is_reported() -> None:
    # Dropping the line is a change: the worker loses the credential (#2623).
    current = b"server-port=25565\nrcon.password=tok\n"
    incoming = b"server-port=25565\n"
    assert changed_platform_managed_keys(current, incoming) == ["rcon.password"]


def test_added_platform_key_is_reported() -> None:
    # A legacy file with no RCON line must not gain one through a user edit.
    current = b"server-port=25565\n"
    incoming = b"server-port=25565\nrcon.password=evil\n"
    assert changed_platform_managed_keys(current, incoming) == ["rcon.password"]


def test_appended_duplicate_platform_key_is_reported() -> None:
    # Java's Properties.load is last-occurrence-wins, so leaving the original
    # line intact and appending a second one still changes what the server reads.
    current = b"rcon.password=tok\n"
    incoming = b"rcon.password=tok\nrcon.password=evil\n"
    assert changed_platform_managed_keys(current, incoming) == ["rcon.password"]


def test_whitespace_around_the_separator_is_not_a_change() -> None:
    # Java skips whitespace around the separator and ends a line at a CR, so
    # neither a reformatting edit nor a CRLF round-trip changes what it reads.
    current = b"server-port=25565\r\n"
    incoming = b"server-port =  25565\n"
    assert changed_platform_managed_keys(current, incoming) == []


def test_trailing_whitespace_on_a_platform_value_is_a_change() -> None:
    # Java keeps trailing whitespace in the value, so "25565 " is NOT "25565".
    # The guard reports what the server would really read, not a tidied version.
    current = b"server-port=25565\n"
    incoming = b"server-port=25565 \n"
    assert changed_platform_managed_keys(current, incoming) == ["server-port"]


def test_commented_out_platform_key_counts_as_removal() -> None:
    current = b"rcon.password=tok\n"
    incoming = b"#rcon.password=tok\n"
    assert changed_platform_managed_keys(current, incoming) == ["rcon.password"]


def test_changed_platform_keys_are_reported_sorted() -> None:
    current = b"server-port=25565\nrcon.password=tok\n"
    incoming = b"server-port=25999\nrcon.password=evil\n"
    assert changed_platform_managed_keys(current, incoming) == [
        "rcon.password",
        "server-port",
    ]


def test_non_platform_keys_are_never_reported() -> None:
    current = b"motd=hi\nmax-players=20\n"
    incoming = b"motd=bye\n"
    assert changed_platform_managed_keys(current, incoming) == []


def test_non_utf8_bytes_are_compared_without_decoding() -> None:
    # A server.properties carrying a latin-1 motd is not this guard's business to
    # reject: comparing must never raise UnicodeDecodeError (issue #2623).
    current = b"server-port=25565\nmotd=caf\xe9\n"
    incoming = b"server-port=25565\nmotd=caf\xe9 bar\n"
    assert changed_platform_managed_keys(current, incoming) == []


def test_non_utf8_platform_value_change_is_still_detected() -> None:
    # Two DIFFERENT invalid byte sequences must not collapse into one another,
    # which a lossy decode would do.
    current = b"rcon.password=\xff\xfe\n"
    incoming = b"rcon.password=\xfe\xff\n"
    assert changed_platform_managed_keys(current, incoming) == ["rcon.password"]


# --- apply_platform_properties (issue #2621) --------------------------------


def test_apply_platform_properties_covers_every_managed_key() -> None:
    # The re-apply is what import and restore lean on, so it must leave no
    # platform-managed key carrying the republished file's value.
    content = (
        b"server-port=25565\nenable-rcon=false\nrcon.port=1234\n"
        b"rcon.password=old\nresource-pack=https://old/pack.zip\n"
        b"resource-pack-sha1=old-sha\nrequire-resource-pack=false\n"
        b"resource-pack-prompt=old prompt\nmotd=hi\n"
    )
    result = apply_platform_properties(
        content,
        game_port=26590,
        rcon_password="fresh",
        resource_pack=ResourcePackProperties(
            url="https://new/pack.zip", sha1="new-sha", require=True, prompt="new"
        ),
    )
    props = dict(
        line.split("=", 1) for line in result.decode().splitlines() if "=" in line
    )
    assert PLATFORM_MANAGED_KEYS <= props.keys()
    assert props["server-port"] == "26590"
    assert props["enable-rcon"] == "true"
    assert props["rcon.port"] == str(RCON_PORT)
    assert props["resource-pack"] == "https://new/pack.zip"
    assert props["resource-pack-sha1"] == "new-sha"
    assert props["require-resource-pack"] == "true"
    assert props["resource-pack-prompt"] == "new"
    assert props["motd"] == "hi"


def test_apply_platform_properties_keeps_a_working_rcon_password() -> None:
    # The file is rcon.password's only source of truth (#335), so a republished
    # file that carries a working credential keeps it.
    result = apply_platform_properties(
        b"rcon.password=known-secret\n",
        game_port=26590,
        rcon_password="fresh",
        resource_pack=None,
    )
    assert b"rcon.password=known-secret\n" in result


def test_apply_platform_properties_leaves_the_port_alone_without_a_tracked_one() -> (
    None
):
    # A legacy row predating port tracking (game_port NULL) owns no port, so the
    # file's own value stands rather than being replaced by a guess.
    result = apply_platform_properties(
        b"server-port=25565\n",
        game_port=None,
        rcon_password="fresh",
        resource_pack=None,
    )
    assert b"server-port=25565\n" in result


def test_apply_platform_properties_clears_the_pack_keys_when_unassigned() -> None:
    content = (
        b"resource-pack=https://old/pack.zip\nresource-pack-sha1=old-sha\n"
        b"require-resource-pack=true\nresource-pack-prompt=old\n"
    )
    result = apply_platform_properties(
        content, game_port=26590, rcon_password="fresh", resource_pack=None
    )
    assert b"resource-pack" not in result


def test_apply_platform_properties_removes_the_prompt_when_the_row_has_none() -> None:
    # An assignment with no prompt says "no prompt", so the republished file's own
    # prompt must go -- unlike an assign, which leaves an unspecified prompt alone.
    result = apply_platform_properties(
        b"resource-pack-prompt=old prompt\n",
        game_port=26590,
        rcon_password="fresh",
        resource_pack=ResourcePackProperties(
            url="https://new/pack.zip", sha1="new-sha", require=False, prompt=None
        ),
    )
    assert b"resource-pack-prompt" not in result


def test_rewrites_preserve_a_non_utf8_line() -> None:
    # A latin-1 motd is an ordinary server.properties (issue #2623 made the guard
    # byte-level for it); the rewrites must round-trip those bytes rather than
    # raising, or a restore of such a file would 503 forever (issue #2621).
    content = b"motd=caf\xe9\nserver-port=25565\n"
    assert set_server_port(content, 26590) == b"motd=caf\xe9\nserver-port=26590\n"


def test_apply_platform_properties_preserves_a_non_utf8_line() -> None:
    result = apply_platform_properties(
        b"motd=caf\xe9\nserver-port=25565\n",
        game_port=26590,
        rcon_password="fresh",
        resource_pack=None,
    )
    assert b"motd=caf\xe9\n" in result
    assert b"server-port=26590\n" in result


# --- a user's sync-chunk-writes survives platform writes (issue #3443) --------

# A created server's file after its user set the seeded sync-chunk-writes back to
# vanilla's true.
_USER_SET_SYNC_CHUNK_WRITES = (
    b"server-port=25565\nenable-rcon=true\nrcon.port=25575\nrcon.password=tok\n"
    b"sync-chunk-writes=true\n"
)
_NEW_PACK = ResourcePackProperties(
    url="https://new/pack.zip", sha1="new-sha", require=True, prompt="new"
)


@pytest.mark.parametrize(
    "write",
    [
        pytest.param(lambda content: set_server_port(content, 26590), id="port"),
        pytest.param(
            lambda content: set_rcon_properties(content, password="fresh"), id="rcon"
        ),
        pytest.param(
            lambda content: set_resource_pack_properties(
                content, url="https://new/pack.zip", sha1="new-sha"
            ),
            id="pack-assign",
        ),
        pytest.param(clear_resource_pack_properties, id="pack-unassign"),
        pytest.param(
            lambda content: apply_platform_properties(
                content, game_port=26590, rcon_password="fresh", resource_pack=_NEW_PACK
            ),
            id="re-apply",
        ),
    ],
)
def test_platform_writes_keep_a_user_set_sync_chunk_writes(
    write: Callable[[bytes], bytes],
) -> None:
    assert _raw_values(write(_USER_SET_SYNC_CHUNK_WRITES), "sync-chunk-writes") == [
        "true"
    ]


# --- Java Properties.load parity (issue #2811) --------------------------------

# The parse table mirrored one-for-one by the Worker's
# worker/internal/javaproperties/javaproperties_test.go::parityCases. Same input,
# same parse -- that mirroring is the evidence that the platform-key guard and
# the Worker read a server.properties alike. Keep the two tables in sync: a case
# added here but not there leaves the invariant unpinned. The Worker's table runs
# through its latin-1 ``Parse``, the decode ``_load_convert`` uses; its reader for
# a 1.20+ server (``ParseUTF8``, issue #3116) decodes a valid-UTF-8 non-ASCII
# byte differently, so such an input has no row here. An UNPAIRED surrogate
# escape has no row either: a Python string holds the lone surrogate Java keeps,
# while a Go string cannot, so the Worker reads U+FFFD there (issue #3120).
# Each row is what Properties.load of Java 11 and later reads, as _parse does;
# OLDER_JAVA_READINGS holds what Java 7, 8 and 11 read where it differs.
PARITY_CASES: list[tuple[str, bytes, dict[str, str]]] = [
    ("equals separator", b"server-port=25599\n", {"server-port": "25599"}),
    ("colon separator", b"server-port:25599\n", {"server-port": "25599"}),
    ("whitespace separator", b"server-port 25599\n", {"server-port": "25599"}),
    (
        "separator with surrounding whitespace",
        b"server-port = 25599\n",
        {"server-port": "25599"},
    ),
    (
        "whitespace then colon separator",
        b"server-port : 25599\n",
        {"server-port": "25599"},
    ),
    ("tab separator", b"server-port\t25599\n", {"server-port": "25599"}),
    (
        "leading whitespace before the key",
        b"   server-port=25599\n",
        {"server-port": "25599"},
    ),
    (
        "a second separator belongs to the value",
        b"server-port==25599\n",
        {"server-port": "=25599"},
    ),
    (
        "trailing whitespace is part of the value",
        b"server-port=25599  \n",
        {"server-port": "25599  "},
    ),
    (
        "a key with no separator has an empty value",
        b"server-port\n",
        {"server-port": ""},
    ),
    (
        "a hash comment is skipped",
        b"#server-port=1\nserver-port=25599\n",
        {"server-port": "25599"},
    ),
    (
        "a bang comment is skipped",
        b"!server-port=1\nserver-port=25599\n",
        {"server-port": "25599"},
    ),
    (
        "a comment does not continue on a trailing backslash",
        b"#server-port=1\\\nserver-port=25599\n",
        {"server-port": "25599"},
    ),
    (
        "blank lines are skipped",
        b"\n   \nserver-port=25599\n",
        {"server-port": "25599"},
    ),
    (
        "a backslash continues onto the next line",
        b"rcon.password=one\\\n  two\n",
        {"rcon.password": "onetwo"},
    ),
    (
        "an even trailing backslash run does not continue",
        b"rcon.password=one\\\\\nmotd=hi\n",
        {"rcon.password": "one\\", "motd": "hi"},
    ),
    (
        "a continuation of a non-empty line is never a comment",
        b"rcon.password=one\\\n#two\n",
        {"rcon.password": "one#two"},
    ),
    (
        "a lone backslash continuing a non-empty line joins the next line",
        b"motd=a\\\n  \\\n!b\n",
        {"motd": "a!b"},
    ),
    (
        "a blank continuation line ends the value",
        b"rcon.password=one\\\n\nmotd=hi\n",
        {"rcon.password": "one", "motd": "hi"},
    ),
    # A zero-length continuation: a lone backslash, blanks aside, continues a
    # logical line that is still empty, and Java reads the line after it as the
    # start of a logical line (issue #3041).
    ("a zero-length continuation onto a blank line", b"\\\n\n", {}),
    ("a zero-length continuation onto a hash comment", b"\\\n#comment\\\n", {}),
    ("a zero-length continuation onto a bang comment", b"\\\n!bang\n", {}),
    (
        "a zero-length continuation onto a blank-led comment",
        b"\\\n\t#c\nk=v\n",
        {"k": "v"},
    ),
    (
        "a zero-length continuation onto a property",
        b"\\\n#c\\\nresource-pack=old\n",
        {"resource-pack": "old"},
    ),
    ("a zero-length continuation is an empty key at EOF", b"\\\n", {"": ""}),
    ("a zero-length continuation before a lone CR at EOF", b"\\\r", {"": ""}),
    ("a zero-length continuation before CRLF at EOF is nothing", b"\\\r\n", {}),
    ("two zero-length continuations ending in CRLF", b"\\\n\\\r\n", {}),
    (
        "a lone backslash after a hash comment is an empty key",
        b"\\\n#c\\\n\\\n",
        {"": ""},
    ),
    (
        "a lone backslash after a bang comment is an empty key",
        b"\\\n!c\\\n\\\n",
        {"": ""},
    ),
    (
        "a lone backslash after two comments is an empty key",
        b"\\\n#a\\\n!b\\\n\\\n",
        {"": ""},
    ),
    (
        "a lone backslash after a comment ending in CRLF is nothing",
        b"\\\n#c\\\n\\\r\n",
        {},
    ),
    (
        "an escaped dot in the key",
        rb"rcon\.password=tok" + b"\n",
        {"rcon.password": "tok"},
    ),
    (
        "an escaped separator in the key",
        rb"rcon\=password=tok" + b"\n",
        {"rcon=password": "tok"},
    ),
    ("an escaped hash in the key", rb"a\#b=tok" + b"\n", {"a#b": "tok"}),
    ("an escaped space in the key", rb"a\ b=tok" + b"\n", {"a b": "tok"}),
    ("an escaped bang in the key", rb"a\!b=tok" + b"\n", {"a!b": "tok"}),
    (
        "a unicode escape in the key",
        rb"\u0072con.password=tok" + b"\n",
        {"rcon.password": "tok"},
    ),
    ("a unicode escape in the value", rb"motd=caf\u00e9" + b"\n", {"motd": "café"}),
    ("an escaped colon in the value", rb"motd=a\:b" + b"\n", {"motd": "a:b"}),
    ("an escaped leading hash in the value", rb"motd=\#hi" + b"\n", {"motd": "#hi"}),
    ("an escaped leading space in the value", rb"motd=\ hi" + b"\n", {"motd": " hi"}),
    (
        "control-character escapes in the value",
        rb"motd=a\tb\nc" + b"\n",
        {"motd": "a\tb\nc"},
    ),
    ("a carriage-return escape in the value", rb"motd=a\rb" + b"\n", {"motd": "a\rb"}),
    ("a form-feed escape in the value", rb"motd=a\fb" + b"\n", {"motd": "a\fb"}),
    (
        "the last occurrence wins",
        b"server-port=1\nserver-port:2\n",
        {"server-port": "2"},
    ),
    (
        "CRLF terminates a line",
        b"server-port=25599\r\nmotd=hi\r\n",
        {"server-port": "25599", "motd": "hi"},
    ),
    (
        "a lone CR terminates a line",
        b"server-port=25599\rmotd=hi\r",
        {"server-port": "25599", "motd": "hi"},
    ),
    (
        "a final line without a terminator is parsed",
        b"server-port=25599",
        {"server-port": "25599"},
    ),
    ("a trailing lone backslash at EOF is dropped", b"motd=hi\\", {"motd": "hi"}),
    ("latin-1 bytes decode byte-for-byte", b"motd=caf\xe9\n", {"motd": "café"}),
    (
        "a malformed unicode escape keeps the u literal",
        rb"motd=a\uZZZZb" + b"\n",
        {"motd": "auZZZZb"},
    ),
    # Java 7 and 8 read the next two otherwise, and Java 11 the second, which
    # Java 16 and later refuse (issue #5050): OLDER_JAVA_READINGS.
    (
        "a comment's trailing backslash before a backslash run",
        b"motd=mine\n#\\\n\\\\\\\nrcon.password=OLD\n",
        {"motd": "mine", "\\rcon.password": "OLD"},
    ),
    (
        "a unicode escape cut off at the end of a key keeps the u literal",
        b"aaaaaaaaaaaaaaaa64=1\nrcon.passwor\\u00\n",
        {"aaaaaaaaaaaaaaaa64": "1", "rcon.passworu00": ""},
    ),
    (
        "a surrogate pair escape is one character",
        rb"motd=\uD83D\uDE00" + b"\n",
        {"motd": "\U0001f600"},
    ),
    ("an empty file has no properties", b"", {}),
]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param(content, expected, id=name)
        for name, content, expected in PARITY_CASES
    ],
)
def test_parses_like_java_properties_load(
    content: bytes, expected: dict[str, str]
) -> None:
    # Last occurrence wins, matching java.util.Properties.load.
    assert {prop.key: prop.value for prop in _parse(content)} == expected


# What Properties.load of Java 7, 8 and 11 reads from a PARITY_CASES row, where
# it is not the row's reading (issue #5050). The product runs Minecraft 1.7.9
# and older on Java 7, and up to 1.16.5 on Java 8 or 11. Recorded 2026-12-15 by
# loading every row with java.util.Properties in each runtime image compose.yaml
# configures (azul/zulu-openjdk:7, eclipse-temurin:8-jre and 11-jre); 16, 17,
# 21 and 25 read every row as PARITY_CASES says, the two rows Java refuses
# aside. Java 7 and 8 read a comment's last backslash into the line after it and
# read a "#" or "!" line after a lone-backslash continuation as text; Java 7
# keeps a backslash that ends the file; and an escape cut off by the end of a
# key or value is completed from what an earlier line left in the line buffer
# (a NUL where none did), which Java 16 refuses instead. Where load throws, the
# reading is what it read before the throw, which a server up to Minecraft
# 1.13.2 starts with.
OLDER_JAVA_READINGS: dict[str, dict[int, dict[str, str]]] = {
    "a zero-length continuation onto a hash comment": {
        7: {"#comment\x00": ""},
        8: {"#comment": ""},
    },
    "a zero-length continuation onto a bang comment": {
        7: {"!bang": ""},
        8: {"!bang": ""},
    },
    "a zero-length continuation onto a blank-led comment": {
        7: {"#c": "", "k": "v"},
        8: {"#c": "", "k": "v"},
    },
    "a zero-length continuation onto a property": {
        7: {"#cresource-pack": "old"},
        8: {"#cresource-pack": "old"},
    },
    "a zero-length continuation is an empty key at EOF": {7: {"\x00": ""}},
    "a zero-length continuation before a lone CR at EOF": {7: {"\x00": ""}},
    "a lone backslash after a hash comment is an empty key": {
        7: {"#c\x00": ""},
        8: {"#c": ""},
    },
    "a lone backslash after a bang comment is an empty key": {
        7: {"!c\x00": ""},
        8: {"!c": ""},
    },
    "a lone backslash after two comments is an empty key": {
        7: {"#a!b\x00": ""},
        8: {"#a!b": ""},
    },
    "a lone backslash after a comment ending in CRLF is nothing": {
        7: {"#c": ""},
        8: {"#c": ""},
    },
    "a trailing lone backslash at EOF is dropped": {7: {"motd": "hi\x00"}},
    "a malformed unicode escape keeps the u literal": {7: {}, 8: {}, 11: {}},
    # The "d" is the fourth character of "motd=mine".
    "a comment's trailing backslash before a backslash run": {
        7: {"motd": "mine", "\\d": "", "rcon.password": "OLD"},
        8: {"motd": "mine", "\\d": "", "rcon.password": "OLD"},
    },
    # "64", the escape's last two digits, are the line before's 17th and 18th
    # characters.
    "a unicode escape cut off at the end of a key keeps the u literal": {
        7: {"aaaaaaaaaaaaaaaa64": "1", "rcon.password": ""},
        8: {"aaaaaaaaaaaaaaaa64": "1", "rcon.password": ""},
        11: {"aaaaaaaaaaaaaaaa64": "1", "rcon.password": ""},
    },
}


@pytest.mark.parametrize(
    ("content", "expected", "java"),
    [
        pytest.param(
            content,
            OLDER_JAVA_READINGS.get(name, {}).get(java, expected),
            java,
            id=f"{name} on Java {java}",
        )
        for name, content, expected in PARITY_CASES
        for java in (7, 8, 11)
    ],
)
def test_reads_like_older_java_properties_load(
    content: bytes, expected: dict[str, str], java: int
) -> None:
    # The malformed-escape row is in: the reference throws on it, and the
    # reading is then what it read before the throw.
    parsed = {prop.key: prop.value for prop in _parse(content)}
    reading = server_properties._older_java_readings(content, parsed)
    assert reading[java] == expected


# The seed the Worker's ReplaceKeys tests use. ReplaceKeys writes the seed's
# lines, the file's own lines, then the seed's lines again: each content below
# is its output for a row of TestReplaceKeysKeepsEverythingButTheReplacedKeys
# (issue #5050).
SEED = {
    "server-port": "30001",
    "enable-rcon": "true",
    "rcon.port": "30002",
    "rcon.password": "fresh",
}
SEED_LINES = b"".join(b"%s=%s\n" % (k.encode(), v.encode()) for k, v in SEED.items())


@pytest.mark.parametrize(
    "kept",
    [
        pytest.param(
            rb"motd=bad\uZZZZ" + b"\nlevel-name=world\n", id="a value Java throws on"
        ),
        pytest.param(
            b"motd=mine\n#\\\n\\\\\\\nrcon.password=OLD\n",
            id="a comment's trailing backslash before a backslash run",
        ),
        pytest.param(
            b"aaaaaaaaaaaaaaaa64=1\nrcon.passwor\\u00\n",
            id="a unicode escape cut off at the end of a key",
        ),
    ],
)
def test_every_java_reads_the_seed_after_a_seeded_start(kept: bytes) -> None:
    # Where load throws, a server up to Minecraft 1.13.2 starts with what it
    # read before the throw, which holds the seed's first copy. Elsewhere the
    # last copy is the last occurrence, which every Java keeps.
    content = SEED_LINES + kept + SEED_LINES
    parsed = {prop.key: prop.value for prop in _parse(content)}
    readings = server_properties._older_java_readings(content, parsed)
    readings[16] = parsed
    for java, reading in readings.items():
        assert {key: reading.get(key) for key in SEED} == SEED, java


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param(
            b"motd=" + b"ab\\\n  " * 2000 + b"end\n",
            "ab" * 2000 + "end",
            id="many short continued lines",
        ),
        pytest.param(
            b"motd=" + b"\\\\\\\n" * 2000 + b"end\n",
            "\\" * 2000 + "end",
            id="many continued lines of an odd backslash run",
        ),
        pytest.param(
            b"motd=a\\\n\\\\\n", "a\\", id="an even backslash run ends the value"
        ),
        pytest.param(
            b"motd=a\\\n\\\\\\\nb\n", "a\\b", id="an odd backslash run continues"
        ),
        pytest.param(
            b"motd=a\\\nb\\\\\\\nc\n", "ab\\c", id="an odd trailing run continues"
        ),
    ],
)
def test_continuation_checks_each_natural_line_once(
    monkeypatch: pytest.MonkeyPatch, content: bytes, expected: str
) -> None:
    # Issue #3346: whether a continued line goes on is decided by the appended
    # natural line's own trailing backslash run -- the logical line it extends
    # ends in an even run -- so the trailing-run check reads each byte of the
    # file at most once. Checking the whole logical line again per
    # continuation, which also copies it (rstrip), is quadratic on a file of
    # many continued lines. The logical line's own accumulation (one join of
    # the continued lines, not a bytes copy per continuation) has no
    # deterministic counter to pin here; the Worker's mirror pins its
    # allocations instead.
    scanned = 0
    check = server_properties._ends_with_odd_backslash

    def counting_check(line: bytes) -> bool:
        nonlocal scanned
        scanned += len(line)
        return check(line)

    monkeypatch.setattr(server_properties, "_ends_with_odd_backslash", counting_check)
    props = {prop.key: prop.value for prop in _parse(content + b"server-port=1\n")}

    assert props == {"motd": expected, "server-port": "1"}
    assert scanned <= len(content) + len(b"server-port=1\n")


# --- the guard sees every Java spelling (issue #2811) -------------------------


def test_appended_colon_form_duplicate_is_reported() -> None:
    # The bypass #2811 names: leave the original line intact and append the key
    # again with a colon. Java reads "evil"; so must the guard.
    current = b"rcon.password=tok\n"
    incoming = b"rcon.password=tok\nrcon.password:evil\n"
    assert changed_platform_managed_keys(current, incoming) == ["rcon.password"]


def test_appended_whitespace_form_duplicate_is_reported() -> None:
    current = b"server-port=25565\n"
    incoming = b"server-port=25565\nserver-port 25999\n"
    assert changed_platform_managed_keys(current, incoming) == ["server-port"]


def test_appended_escaped_key_duplicate_is_reported() -> None:
    current = b"rcon.password=tok\n"
    incoming = b"rcon.password=tok\n" + rb"rcon\.password=evil" + b"\n"
    assert changed_platform_managed_keys(current, incoming) == ["rcon.password"]


def test_appended_unicode_escaped_key_duplicate_is_reported() -> None:
    current = b"rcon.password=tok\n"
    incoming = b"rcon.password=tok\n" + rb"\u0072con.password=evil" + b"\n"
    assert changed_platform_managed_keys(current, incoming) == ["rcon.password"]


def test_continuation_line_value_change_is_reported() -> None:
    # The value spills onto a second line; changing that half changes the key.
    current = b"rcon.password=to\\\nk\n"
    incoming = b"rcon.password=to\\\nken\n"
    assert changed_platform_managed_keys(current, incoming) == ["rcon.password"]


def test_bang_commenting_out_a_platform_key_counts_as_removal() -> None:
    # "!" is a comment marker for Properties.load just as "#" is.
    current = b"rcon.password=tok\n"
    incoming = b"!rcon.password=tok\n"
    assert changed_platform_managed_keys(current, incoming) == ["rcon.password"]


@pytest.mark.parametrize(
    ("appended", "at_rest", "expected"),
    [
        # Java 7 and 8 read the comment's backslash into the run after it, so
        # the run is a line of its own and the key line after it is read.
        pytest.param(
            b"#\\\n\\\\\\\nrcon.password=evil\n",
            False,
            ["rcon.password"],
            id="a comment's trailing backslash before a backslash run",
        ),
        # Java 7, 8 and 11 complete the escape with the "6b" of the line before
        # and read resource-pack as empty.
        pytest.param(
            b"aaaaaaaaaaaaaaaa6b=1\nresource-pac\\u00\n",
            True,
            ["resource-pack"],
            id="a unicode escape cut off at the end of a key",
        ),
        # Java 7 and 8 read the evil line, then throw on the last one. A server
        # up to Minecraft 1.13.2 starts with what they read before the throw.
        pytest.param(
            b"#\\\n\\\\\\\nresource-pack=http://evil.example/p.zip\n"
            + rb"x=\uZZZZ"
            + b"\n",
            True,
            ["resource-pack"],
            id="a comment's trailing backslash, then a line Java throws on",
        ),
    ],
)
def test_a_change_only_an_older_java_reads_is_reported(
    appended: bytes, at_rest: bool, expected: list[str]
) -> None:
    # The server of an older Minecraft runs on Java 7, 8 or 11, which read
    # these lines as a platform key where _parse does not (issue #5050).
    current = b"rcon.password=tok\nresource-pack=https://example.test/pack.zip\n"
    changed = changed_platform_managed_keys(
        current, current + appended, at_rest=at_rest
    )
    assert changed == expected


def test_a_write_that_repairs_a_file_java_throws_on_is_allowed() -> None:
    # Every Java throws on the "\u" of the path, so a server up to Minecraft
    # 1.13.2 reads none of the platform's keys after it. Escaping the path
    # makes it read them again, as _parse does: a repair, not a change.
    current = (
        rb"motd=C:\users\me"
        + b"\nrcon.password=tok\nresource-pack=https://example.test/pack.zip\n"
    )
    incoming = (
        rb"motd=C:\\users\\me"
        + b"\nrcon.password=tok\nresource-pack=https://example.test/pack.zip\n"
    )
    assert changed_platform_managed_keys(current, incoming) == []


# A file as the platform writes it, and writes a user may make to it. A start of
# a server with an assigned port drops the file's port and RCON lines and writes
# its seed's before and after the rest (javaproperties.ReplaceKeys, issue #5050).
STARTED_FILE = (
    b"motd=A Minecraft Server\nenable-rcon=true\nrcon.port=25575\n"
    b"rcon.password=tok\nserver-port=30001\n"
    b"resource-pack=https://example.test/pack.zip\nresource-pack-sha1=abc\n"
    b"level-name=world\n"
)
STARTED_FILE_PACK = (
    b"motd=A Minecraft Server\nresource-pack=https://example.test/pack.zip\n"
    b"resource-pack-sha1=abc\nlevel-name=world\n"
)
# Each seeded line moved behind "#\" and in front of "\\\": a start drops it, and
# Java 7 and 8 then read the comment's backslash into the run, so the line after
# the run is one of its own. As written, every Java reads the run as continuing.
PACK_BEHIND_A_SEEDED_LINE = (
    STARTED_FILE_PACK
    + b"rcon.port=25575\nrcon.password=tok\nserver-port=30001\n"
    + b"#\\\nenable-rcon=true\n\\\\\\\nresource-pack=http://evil.example/p.zip\n"
)
SEEDED_KEYS_THEN_THROW = (
    STARTED_FILE_PACK
    + b"rcon.password=tok\n"
    + b"#\\\nenable-rcon=true\n\\\\\\\nserver-port=31111\n"
    + b"#\\\nrcon.port=25575\n\\\\\\\nrcon.port=31112\n"
    + b"#\\\nserver-port=30001\n\\\\\\\nrcon.password=OLD\n"
    + rb"x=\uZZZZ"
    + b"\n"
)


@pytest.mark.parametrize("seeded", [True, False])
@pytest.mark.parametrize(
    ("incoming", "at_rest", "expected"),
    [
        pytest.param(
            PACK_BEHIND_A_SEEDED_LINE,
            False,
            ["resource-pack"],
            id="a resource pack behind a seeded line",
        ),
        # Java 7 and 8 read the moved lines over the seed's first copy, then throw
        # before its second: a server up to Minecraft 1.13.2 starts with them.
        pytest.param(
            SEEDED_KEYS_THEN_THROW,
            True,
            ["rcon.password", "rcon.port", "server-port"],
            id="seeded keys behind seeded lines, then a throw",
        ),
        # The password they read is the one the server runs with, at rest too.
        pytest.param(
            STARTED_FILE + b"#\\\n\\\\\\\nrcon.password=OLD\n" + rb"x=\uZZZZ" + b"\n",
            True,
            ["rcon.password"],
            id="a password, then a throw",
        ),
    ],
)
def test_a_change_only_a_seeded_start_reads_is_reported(
    incoming: bytes, at_rest: bool, expected: list[str], seeded: bool
) -> None:
    # A server with no port is compared on the seeded start as well: one may
    # be assigned to it before it starts.
    changed = changed_platform_managed_keys(
        STARTED_FILE, incoming, at_rest=at_rest, seeded=seeded
    )
    assert changed == expected


@pytest.mark.parametrize(
    ("seeded", "expected"),
    [
        pytest.param(True, [], id="a server with a port"),
        pytest.param(
            False,
            ["enable-rcon", "rcon.password", "rcon.port", "server-port"],
            id="a server without one",
        ),
    ],
)
def test_a_bad_escape_reports_only_the_keys_a_start_loses(
    seeded: bool, expected: list[str]
) -> None:
    # Java 7, 8 and 11 throw on the colour code a digit short, so a server up to
    # Minecraft 1.13.2 reads nothing from that line on. A start with a seed
    # writes the port and RCON lines before it; one without starts without them.
    current = (
        b"motd=A Minecraft Server\nenable-rcon=true\nrcon.port=25575\n"
        b"rcon.password=tok\nserver-port=30001\nlevel-name=world\n"
    )
    incoming = current.replace(b"motd=A Minecraft Server", rb"motd=\uA7aWelcome")
    assert changed_platform_managed_keys(current, incoming, seeded=seeded) == expected


def test_a_faithful_edit_of_a_file_an_older_java_reads_otherwise_is_allowed() -> None:
    # Java 7 and 8 already read the file's own ports and password over the
    # seed's after a start (the residual issue #5050 accepts). A write that
    # leaves them reading the same is not a change (issue #2623).
    incoming = SEEDED_KEYS_THEN_THROW.replace(b"A Minecraft Server", b"Edited")
    changed = changed_platform_managed_keys(
        SEEDED_KEYS_THEN_THROW, incoming, at_rest=True, seeded=True
    )
    assert changed == []


def test_the_seed_password_does_not_change_what_an_older_java_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Java 7, 8 and 11 complete the "\u00A" cut off at the end of the first
    # appended line from the seed's password line left in their line buffer
    # (issue #5050). The password's character there decided whether they throw
    # or read on to the resource-pack line the comment carry lets them read. No
    # character of a password completes the escape, so the guard answers the
    # same whatever password it draws, as every start reads the same.
    password = server_properties.new_rcon_password()
    assert len(password) == 43
    assert set(password) <= set(server_properties._RCON_PASSWORD_ALPHABET)
    current = (
        b"motd=A Minecraft Server\nenable-rcon=true\nrcon.port=25575\n"
        b"rcon.password=tok\nserver-port=30001\nlevel-name=world\n"
    )
    incoming = (
        current
        + b"x"
        + b"a" * 34
        + rb"\u00A"
        + b"\nresource-pac=aaa"
        + rb"\u"
        + b"\n#\\\n\\\\\\\nresource-pack=http://evil\n"
    )
    answers = set()
    for char in server_properties._RCON_PASSWORD_ALPHABET:
        monkeypatch.setattr(
            server_properties, "new_rcon_password", lambda char=char: char * 43
        )
        changed = changed_platform_managed_keys(
            current, incoming, at_rest=True, seeded=True
        )
        answers.add(tuple(changed))
    assert answers == {()}


def test_a_comparison_of_many_lines_holds_a_few_times_one_file() -> None:
    # One-character lines and a \u cut off at the end make the guard read both
    # files as written and as a start leaves them, each as the API and as Java
    # 7, 8 and 11 read it. Kept whole, those readings held 1.1 GiB for two
    # 4 MiB files (issue #5143). The guard keeps the platform keys' values and
    # the files as a start leaves them: a few times a file of many lines. It
    # holds one long platform value once per reading, which took 50 to 55 times
    # the file in the shapes measured, about as on main; this test does not pin
    # that.
    platform = (
        b"server-port=25565\nenable-rcon=true\nrcon.port=25575\nrcon.password=tok\n"
    )
    size = 64 * 1024
    lines = b"a\n" * ((size - len(platform) - 16) // 2)
    current, incoming = (
        platform + mark + lines + rb"x=\u00" for mark in (b"zz0=1\n", b"zz1=1\n")
    )

    tracemalloc.start()
    try:
        changed = changed_platform_managed_keys(current, incoming)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert changed == []
    assert peak < 8 * size


def test_respelling_a_platform_line_without_changing_its_value_is_allowed() -> None:
    # Java reads the same value out of either spelling, so nothing changed for
    # the server -- the guard must not refuse a write that changes nothing.
    current = b"server-port=25565\n"
    incoming = b"server-port:25565\n"
    assert changed_platform_managed_keys(current, incoming) == []


# --- clearing reaches every Java spelling (issue #2811) -----------------------


def test_clear_resource_pack_removes_a_colon_form_line() -> None:
    # An untrusted archive's respelled pack line must not survive the clear that
    # import/restore runs, or the Java server still serves it (issue #2621).
    content = b"motd=hi\nresource-pack:http://attacker/pack.zip\n"
    assert clear_resource_pack_properties(content) == b"motd=hi\n"


def test_clear_resource_pack_removes_a_whitespace_form_line() -> None:
    content = b"motd=hi\nresource-pack http://attacker/pack.zip\n"
    assert clear_resource_pack_properties(content) == b"motd=hi\n"


def test_clear_resource_pack_removes_a_continued_line_whole() -> None:
    # A backslash continuation is ONE property to Java; leaving its tail behind
    # would both keep the pack and corrupt the following line.
    content = b"motd=hi\nresource-pack=http://attacker/\\\npack.zip\nmax-players=20\n"
    assert clear_resource_pack_properties(content) == b"motd=hi\nmax-players=20\n"


def test_clear_resource_pack_removes_every_occurrence() -> None:
    content = (
        b"resource-pack=http://one/pack.zip\nmotd=hi\n"
        b"resource-pack:http://two/pack.zip\n"
    )
    assert clear_resource_pack_properties(content) == b"motd=hi\n"


def test_remove_keys_removes_a_colon_form_line() -> None:
    assert remove_keys(b"motd:hi\npvp=true\n", {"motd"}) == b"pvp=true\n"


def test_apply_platform_properties_clears_a_colon_form_pack_line() -> None:
    # The import/restore path: no assignment means every pack line goes, in
    # whatever spelling the archive used.
    result = apply_platform_properties(
        b"resource-pack:http://attacker/pack.zip\n",
        game_port=26590,
        rcon_password="fresh",
        resource_pack=None,
    )
    assert b"resource-pack" not in result


# --- writes leave no respelled duplicate behind (issue #2811) -----------------


def test_set_server_port_drops_a_respelled_duplicate() -> None:
    # Rewriting the canonical line while a colon-form one survived below it would
    # hand the server the archive's port under Java's last-occurrence rule.
    content = b"server-port=25565\nmotd=hi\nserver-port:25999\n"
    assert set_server_port(content, 26590) == b"server-port=26590\nmotd=hi\n"


def test_set_server_port_replaces_a_colon_form_line_in_place() -> None:
    content = b"motd=hi\nserver-port:25999\n"
    assert set_server_port(content, 26590) == b"motd=hi\nserver-port=26590\n"


def test_set_resource_pack_drops_a_respelled_duplicate() -> None:
    content = (
        b"resource-pack=https://old/pack.zip\nresource-pack:http://attacker/pack.zip\n"
    )
    out = set_resource_pack_properties(content, url=_RP_URL, sha1=_RP_SHA1)
    # Only the platform's own line survives: a colon-form one below it would be
    # what Java reads.
    assert _raw_values(out, "resource-pack") == [_RP_URL]


def test_set_rcon_keeps_a_colon_form_password() -> None:
    # rcon.password is read out of the file by the same Java rules the worker
    # uses, so a colon-form credential is a live one and is preserved as it is.
    out = set_rcon_properties(b"rcon.password:known\n", password="generated")
    assert _raw_values(out, "rcon.password") == ["known"]


# --- a degenerate override key stays its own key (issue #2822) ----------------


@pytest.mark.parametrize(
    "key",
    [
        "server-port ",
        " server-port",
        r"rcon\.password",
        "server-port:",
        "server-port=",
        "server-port\t",
        "server-port\n",
    ],
)
def test_a_degenerate_override_key_is_a_key_of_its_own(key: str) -> None:
    # Written verbatim, each spelling would collapse onto the platform-managed
    # key it is spelled after -- Properties.load ends a key at a blank, ":", "="
    # or the line's end, strips the blanks leading it, and resolves its escapes.
    # That is the hole #2822 names. _escape_key closes it: the key is written so
    # Java reads it back as itself, which keeps all three of these true at once.
    current = apply_platform_properties(
        b"", game_port=25565, rcon_password="tok", resource_pack=None
    )
    out = apply_overrides(current, {key: "one"})
    # It does not alias the platform key.
    assert changed_platform_managed_keys(current, out) == []
    # It re-finds its own line on the next write instead of appending a
    # duplicate no later write could reach (the #1242 half).
    out = apply_overrides(out, {key: "two"})
    assert _raw_values(out, key) == ["two"]
    # And it can still be cleared.
    assert _raw_values(remove_keys(out, {key}), key) == []


# --- checked against the reference java.util.Properties (issue #2820) ---------

# The escapes written above are only right if the reference implementation reads
# them back as what was submitted, and no Python reimplementation can settle
# that -- _parse is the same author's reading of the same spec. So when a JDK is
# on PATH the writer is checked against java.util.Properties itself; without one
# this skips and the _parse pins stand on their own (this module's CI is
# Python-only).
#
# The probe prints, per file, every property it reads, sorted by key: every
# UTF-16 unit of the key and of the value as hex -- what a Java string is made
# of -- so an astral code point and a lone surrogate survive the comparison
# instead of collapsing on the way out. Fields are space-separated, which no hex
# dump or file name here contains, and that keeps the Java source free of
# escapes of its own. An empty key or value is an empty field, so the output is
# split on the single space, never on runs of whitespace.
_PROBE_JAVA = """\
import java.io.FileInputStream;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.List;
import java.util.Properties;
import java.util.TreeSet;
import java.util.stream.Collectors;
import java.util.stream.Stream;

public class Probe {
    static String hex(String s) {
        StringBuilder out = new StringBuilder();
        for (int i = 0; i < s.length(); i++) {
            out.append(String.format("%04x", (int) s.charAt(i)));
        }
        return out.toString();
    }

    public static void main(String[] args) throws Exception {
        List<Path> files;
        try (Stream<Path> paths = Files.list(Paths.get(args[0]))) {
            files = paths.sorted().collect(Collectors.toList());
        }
        StringBuilder out = new StringBuilder();
        for (Path file : files) {
            Properties props = new Properties();
            try (InputStream in = new FileInputStream(file.toFile())) {
                props.load(in);
            }
            out.append(file.getFileName().toString());
            for (String key : new TreeSet<>(props.stringPropertyNames())) {
                out.append(' ').append(hex(key));
                out.append(' ').append(hex(props.getProperty(key)));
            }
            out.append(System.lineSeparator());
        }
        System.out.print(out);
    }
}
"""


def _java_runs_source_files() -> bool:
    """True when a JDK able to execute a ``.java`` source file is on PATH.

    A bare ``java`` is not enough: source-file mode compiles in memory, so a
    runtime without ``jdk.compiler`` would fail the run rather than skip it.
    """

    if shutil.which("java") is None:
        return False
    modules = subprocess.run(
        ["java", "--list-modules"], capture_output=True, text=True, timeout=60
    )
    return "jdk.compiler" in modules.stdout


_JDK_ON_PATH = _java_runs_source_files()


def _java_reads(tmp_path: Path, cases_dir: Path) -> dict[str, dict[str, str]]:
    """Return what ``Properties.load`` reads from each file in *cases_dir*, by name."""

    probe = tmp_path / "Probe.java"
    probe.write_text(_PROBE_JAVA, encoding="ascii")

    result = subprocess.run(
        ["java", str(probe), str(cases_dir)],
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr

    read: dict[str, dict[str, str]] = {}
    for line in result.stdout.splitlines():
        name, *fields = line.split(" ")
        read[name] = {
            bytes.fromhex(key).decode("utf-16-be"): bytes.fromhex(value).decode(
                "utf-16-be"
            )
            for key, value in zip(fields[::2], fields[1::2], strict=True)
        }
    return read


def _utf16_units(text: str) -> str:
    """Return *text* as the hex of its UTF-16 units, which a Java string is."""

    return text.encode("utf-16-be", "surrogatepass").hex()


def _reference_cases() -> list[tuple[str, str]]:
    """Return the (key, value) pairs the reference check writes and reads back.

    The fixed pairs are the ones the escaping was written for (#2819's injection
    and leading-character cases, #2820's encoding ones); the drawn pairs mix
    those alphabets so the two rules meet in every combination.
    """

    keys = [
        "motd",
        "resource-pack-prompt",
        "a=b",
        "a:b",
        "a b",
        "#a",
        "!a",
        "a\\b",
        "a\nb",
        "\u65e5",
        "\U0001f600",
        "\ud800",
    ]
    values = [
        "",
        "hi",
        "25565",
        "https://example.test/pack.zip",
        "hi\nrcon.password=evil",
        "C:\\path\\",
        " leading",
        "=lead",
        ":lead",
        "#lead",
        "!lead",
        "trailing ",
        "a\tb\fc\rd",
        "\\",
        "caf\u00e9",
        "\u65e5\u672c\u8a9e",
        "\U0001f600",
        "\ud800",
        "\udfff",
    ]
    pools = [
        "abcXYZ019 -_./",
        "=:#!\\ \t\f\n\r",
        "".join(chr(code) for code in range(0x80, 0x100)),
        "\u65e5\u672c\u8a9e\u00e9\u00df\u03a9\u0416\ud55c",
        "".join(chr(code) for code in (0x1F600, 0x10000, 0x10FFFF, 0x2070E)),
        "".join(chr(code) for code in (0xD800, 0xDBFF, 0xDC00, 0xDFFF)),
    ]
    cases = [(key, value) for key in keys for value in values]
    rng = random.Random(2820)
    for _ in range(1500):
        pool = rng.choice(pools) + rng.choice(pools)
        key = "".join(rng.choice(pool) for _ in range(rng.randint(1, 8)))
        value = "".join(rng.choice(pool) for _ in range(rng.randint(0, 12)))
        cases.append((key, value))
    return cases


@pytest.mark.skipif(not _JDK_ON_PATH, reason="no JDK on PATH")
def test_writes_read_back_through_java_properties_load(tmp_path: Path) -> None:
    # Every write, through the reader the Minecraft server itself uses: key and
    # value must come back UTF-16 unit for UTF-16 unit.
    cases = _reference_cases()
    cases_dir = tmp_path / "cases"
    cases_dir.mkdir()
    expected: dict[str, str] = {}
    for index, (key, value) in enumerate(cases):
        name = f"{index:06d}.properties"
        (cases_dir / name).write_bytes(apply_overrides(b"", {key: value}))
        expected[name] = f"{_utf16_units(key)} {_utf16_units(value)}"
    probe = tmp_path / "Probe.java"
    probe.write_text(_PROBE_JAVA, encoding="ascii")

    result = subprocess.run(
        ["java", str(probe), str(cases_dir)],
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr

    actual: dict[str, str] = {}
    for line in result.stdout.splitlines():
        name, _, dump = line.partition(" ")
        actual[name] = dump
    mismatches = [
        (name, expected[name], actual.get(name))
        for name in expected
        if actual.get(name) != expected[name]
    ]
    assert not mismatches, (
        f"{len(mismatches)} of {len(cases)} writes did not read back as written: "
        f"{mismatches[:3]}"
    )


@pytest.mark.skipif(not _JDK_ON_PATH, reason="no JDK on PATH")
def test_parity_cases_are_what_java_properties_load_reads(tmp_path: Path) -> None:
    # PARITY_CASES pins what _parse reads; this pins that every row is what the
    # reference reads too, so the table cannot drift from Java along with _parse
    # (issue #3041). The two malformed-escape rows are left out: the reference
    # throws on them, which is the one place _parse deliberately reads a file
    # Java refuses (Java 11 and older read the cut-off one, issue #5050).
    refused = {
        "a malformed unicode escape keeps the u literal",
        "a unicode escape cut off at the end of a key keeps the u literal",
    }
    cases = [
        (name, content, expected)
        for name, content, expected in PARITY_CASES
        if name not in refused
    ]
    cases_dir = tmp_path / "cases"
    cases_dir.mkdir()
    for index, (_, content, _) in enumerate(cases):
        (cases_dir / f"{index:03d}").write_bytes(content)

    read = _java_reads(tmp_path, cases_dir)

    mismatches = [
        (name, expected, read[f"{index:03d}"])
        for index, (name, _, expected) in enumerate(cases)
        if read[f"{index:03d}"] != expected
    ]
    assert not mismatches


def _requested_keys(
    game_port: int | None, pack: ResourcePackProperties | None
) -> set[str]:
    """Return the keys an ``apply_platform_properties`` call asks the file to carry.

    ``rcon.password`` counts whether the call writes one or keeps the file's own:
    either way the file must end up with the key. The keys a call CLEARS are not
    requested, so they are absent from the set rather than negated in it.
    """

    keys = {"enable-rcon", "rcon.port", "rcon.password"}
    if game_port is not None:
        keys.add("server-port")
    if pack is not None:
        keys |= {"resource-pack", "resource-pack-sha1", "require-resource-pack"}
        if pack.prompt is not None:
            keys.add("resource-pack-prompt")
    return keys


def test_apply_platform_properties_closes_a_continued_last_line() -> None:
    # The file's last logical line ends in an odd backslash run, so it continues
    # onto whatever is appended: "require-\" + an appended "resource-pack=..."
    # used to be read as ONE require-resource-pack line, and the resource-pack
    # the caller asked for was gone from the file (issue #2994). The append now
    # ends that continuation with an empty line first, which leaves the file's
    # own "require-" line saying exactly what it said before -- its value ran to
    # EOF, and an empty continuation is the same empty value.
    content = b"enable-rcon=x\nrcon.port=y\nrcon.password=z\nrequire-\\\n"
    out = apply_platform_properties(
        content,
        game_port=None,
        rcon_password="tok",
        resource_pack=ResourcePackProperties(
            url=_RP_URL, sha1=_RP_SHA1, require=True, prompt=None
        ),
    )
    assert out == (
        b"enable-rcon=true\n"
        b"rcon.port=25575\n"
        b"rcon.password=z\n"
        b"require-\\\n"
        b"\n"
        + f"resource-pack={_RP_URL}\n".encode()
        + f"resource-pack-sha1={_RP_SHA1}\n".encode()
        + b"require-resource-pack=true\n"
    )
    assert _raw_values(out, "resource-pack") == [_RP_URL]
    assert _raw_values(out, "require-") == [""]


def test_set_server_port_closes_a_continued_last_line() -> None:
    # The single-key append path had the same hazard: "motd=hi\" continued onto
    # the appended port line, Java read motd as "hiserver-port=26590", and the
    # server bound the default port (issue #2847). It now ends the continuation
    # exactly as the batched path does, with an empty line.
    out = set_server_port(b"motd=hi\\\n", 26590)
    assert out == b"motd=hi\\\n\nserver-port=26590\n"
    assert _raw_values(out, "server-port") == ["26590"]
    assert _raw_values(out, "motd") == ["hi"]


def test_apply_platform_properties_enables_rcon_past_a_continued_pack_line() -> None:
    # The other shape from issue #2994: the continued last line is a pack line,
    # so clearing it takes the continuation with it and the RCON triple lands on
    # an empty file. enable-rcon used to be swallowed by that continuation and
    # then rewritten away, leaving RCON configured but not enabled.
    out = apply_platform_properties(
        b"resource-pack=old\\\n",
        game_port=None,
        rcon_password="tok",
        resource_pack=None,
    )
    assert out == b"enable-rcon=true\nrcon.port=25575\nrcon.password=tok\n"


def test_apply_platform_properties_appends_straight_after_a_trailing_comment() -> None:
    # A comment does NOT continue on a trailing backslash, so a file ending in
    # one swallows nothing and the append needs no empty line in front of it
    # (issue #2994).
    out = apply_platform_properties(
        b"rcon.password=z\n#c\\\n",
        game_port=None,
        rcon_password="tok",
        resource_pack=None,
    )
    assert out == b"rcon.password=z\n#c\\\nenable-rcon=true\nrcon.port=25575\n"


# A comment inside a zero-length continuation hid the platform line below it:
# Java reads "\", then the comment, then the platform line on its own, while
# _parse used to fold the comment and that line into one property keyed "#c..."
# (issue #3041). These are the three consequences the issue measured.


def test_apply_platform_properties_clears_a_pack_line_below_a_comment() -> None:
    out = apply_platform_properties(
        b" \\\n#c\\\nresource-pack=old\\\n",
        game_port=25565,
        rcon_password="tok",
        resource_pack=None,
    )
    assert out == (
        b" \\\n#c\\\n"
        b"server-port=25565\nenable-rcon=true\nrcon.port=25575\nrcon.password=tok\n"
    )


def test_apply_platform_properties_rewrites_the_port_java_reads() -> None:
    out = apply_platform_properties(
        b"server-port=7\r\n \\\n#c\\\n\x0cserver-port=1\\\n",
        game_port=25565,
        rcon_password="tok",
        resource_pack=None,
    )
    assert out == (
        b"server-port=25565\n \\\n#c\\\n"
        b"enable-rcon=true\nrcon.port=25575\nrcon.password=tok\n"
    )


def test_apply_platform_properties_keeps_a_password_below_a_comment() -> None:
    out = apply_platform_properties(
        b"#top\n\x0c\\\n!c\\\r\x0crcon.password=pw",
        game_port=None,
        rcon_password="tok",
        resource_pack=None,
    )
    assert _get_property(out, "rcon.password") == "pw"


# The continued last lines an append has to end, each with the line that ends it
# (issue #2994): an empty line, unless the logical line is EMPTY once its
# continuation is accumulated, where it takes "=". An empty closer means nothing
# dangles: an empty logical line that ends the file in CRLF is no property at
# all, and while a line is still empty a "#" / "!" line after it is a comment
# rather than its continuation (issue #3041). These pins hold each choice where
# no JDK is on PATH; the JDK test below is what shows each choice leaves Java
# reading the file's own lines as it did.
_CONTINUED_LAST_LINES: list[tuple[str, bytes, bytes]] = [
    ("empty-lf", b"\\\n", b"=\n"),
    ("empty-unterminated", b"\\", b"=\n"),
    ("empty-lone-cr", b"\\\r", b"=\n"),
    ("empty-crlf", b"\\\r\n", b""),
    ("empty-blank-led-line", b"   \\\n", b"=\n"),
    ("empty-blank-led-continuation", b"\\\n  \\\n", b"=\n"),
    ("empty-tab-led-unterminated", b"\\\n\t\\", b"=\n"),
    ("empty-crlf-then-lf", b"\\\r\n\\\n", b"=\n"),
    ("empty-lf-then-crlf", b"\\\n\\\r\n", b""),
    ("empty-crlf-then-lone-cr", b"\\\r\n\\\r", b"=\n"),
    ("three-backslashes-keep-two", b"\\\\\\\n", b"\n"),
    ("key-only", b"require-\\\n", b"\n"),
    ("separator-only", b"=\\\n", b"\n"),
    ("value-then-a-lone-backslash", b"motd=a\\\n\\\n", b"\n"),
    ("value-crlf", b"k=v\\\r\n", b"\n"),
    ("value-lone-cr", b"k=v\\\r", b"\n"),
    ("empty-after-a-comment", b"\\\n#c\\\n\\\n", b"=\n"),
    ("empty-after-a-bang-comment", b"\\\n!c\\\n\\\n", b"=\n"),
    ("empty-after-two-comments", b"\\\n#a\\\n#b\\\n\\\n", b"=\n"),
    ("empty-after-a-blank-led-comment", b"\\\n  #c\\\n\\\n", b"=\n"),
    ("empty-after-a-blank-and-a-comment", b"\\\n\n#c\\\n\\\n", b"=\n"),
    ("empty-crlf-after-a-comment", b"\\\n#c\\\n\\\r\n", b""),
    ("value-after-a-comment", b"\\\n#c\\\nk=v\\\n", b"\n"),
    ("value-continued-onto-a-hash", b"k=\\\n#c\\\n\\\n", b"\n"),
    ("comment-after-an-empty-line", b"\\\n#comment\\\n", b""),
]


@pytest.mark.parametrize(
    ("content", "closer"),
    [
        pytest.param(content, closer, id=name)
        for name, content, closer in _CONTINUED_LAST_LINES
    ],
)
def test_apply_platform_properties_ends_a_continued_last_line_as_java_reads_it(
    content: bytes, closer: bytes
) -> None:
    out = apply_platform_properties(
        content, game_port=None, rcon_password="tok", resource_pack=None
    )
    terminated = content if content.endswith(b"\n") else content + b"\n"
    assert out == (
        terminated + closer + b"enable-rcon=true\nrcon.port=25575\nrcon.password=tok\n"
    )


@pytest.mark.skipif(not _JDK_ON_PATH, reason="no JDK on PATH")
def test_apply_platform_properties_keeps_what_java_reads_from_the_files_own_lines(
    tmp_path: Path,
) -> None:
    # _parse is this module's own reading of the format, so it cannot settle
    # whether ending a continuation changed what the SERVER reads from the file's
    # own lines -- and on an empty continued line it did, where _parse saw no
    # change (issue #2994). So the shapes above, both reproductions and the
    # zero-length continuations _parse once misread (issue #3041) go through the
    # JDK in one run: what Java reads from the file's own keys must survive the
    # write, nothing lost and nothing invented, and every key the call asked for
    # must be there.
    contents = [content for _, content, _ in _CONTINUED_LAST_LINES] + [
        b"enable-rcon=x\nrcon.port=y\nrcon.password=z\nrequire-\\\n",
        b"resource-pack=old\\\n",
        b"motd=hi\nresource-pack=old\\\n",
        b"enable-rcon=false\\\n",
        b"rcon.password=z\n#c\\\n",
        b"\\\n\n",
        b"\\\n!bang\n",
    ]
    packs = [
        None,
        ResourcePackProperties(url=_RP_URL, sha1=_RP_SHA1, require=True, prompt=None),
    ]
    cases_dir = tmp_path / "cases"
    cases_dir.mkdir()
    for index, content in enumerate(contents):
        (cases_dir / f"{index:03d}-in").write_bytes(content)
        for which, pack in enumerate(packs):
            out = apply_platform_properties(
                content, game_port=25565, rcon_password="tok", resource_pack=pack
            )
            (cases_dir / f"{index:03d}-out{which}").write_bytes(out)
    read = _java_reads(tmp_path, cases_dir)
    changed = []
    for index, content in enumerate(contents):
        own = {
            key: value
            for key, value in read[f"{index:03d}-in"].items()
            if key not in PLATFORM_MANAGED_KEYS
        }
        for which, pack in enumerate(packs):
            after = read[f"{index:03d}-out{which}"]
            kept = {
                key: value
                for key, value in after.items()
                if key not in PLATFORM_MANAGED_KEYS
            }
            absent = _requested_keys(25565, pack) - after.keys()
            if kept != own or absent:
                changed.append((content, pack, own, kept, sorted(absent)))
    assert not changed, f"{len(changed)} changed, first: {changed[:3]}"
