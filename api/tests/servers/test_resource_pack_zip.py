"""Tests for resource pack zip validation and normalization (issue #1192).

Constructs zips programmatically with ``zipfile.ZipFile`` + ``io.BytesIO``.
"""

from __future__ import annotations

import io
import json
import struct
import tracemalloc
import zipfile
from typing import NoReturn

import pytest

from mc_server_dashboard_api.servers.application.resource_pack_zip import (
    validate_and_normalize,
)
from mc_server_dashboard_api.servers.domain.errors import InvalidResourcePackError
from tests.servers.test_files import _INFLATING_METHODS, _zeros_zip

_VALID_MCMETA = json.dumps({"pack": {"pack_format": 15, "description": "Test"}})


def _normalized(content: bytes) -> bytes:
    """The pack :func:`validate_and_normalize` makes of ``content``, read whole."""
    with validate_and_normalize(io.BytesIO(content)) as pack:
        pack.seek(0)
        return pack.read()


def _make_zip(entries: dict[str, str | bytes]) -> bytes:
    """Build a zip in memory from {path: content} pairs."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


class TestValidPackAtRoot:
    def test_accepted_as_is(self) -> None:
        content = _make_zip(
            {
                "pack.mcmeta": _VALID_MCMETA,
                "assets/minecraft/textures/block/stone.png": b"PNG",
            }
        )
        result = _normalized(content)
        # Verify pack.mcmeta is at root in the result
        with zipfile.ZipFile(io.BytesIO(result)) as zf:
            assert "pack.mcmeta" in zf.namelist()
            mcmeta = json.loads(zf.read("pack.mcmeta"))
            assert mcmeta["pack"]["pack_format"] == 15


class TestMinFormatWithoutPackFormat:
    """A pack.mcmeta that declares ``min_format`` and ``max_format`` and no
    ``pack_format``, the format since Java Edition 1.21.9, is accepted, and one
    that declares only ``min_format`` is refused (issue #4736).
    """

    def test_integer_min_format_accepted(self) -> None:
        mcmeta = {"pack": {"description": "x", "min_format": 69, "max_format": 69}}
        content = _make_zip({"pack.mcmeta": json.dumps(mcmeta)})
        assert _normalized(content) == content

    def test_major_minor_min_format_accepted(self) -> None:
        mcmeta = {"pack": {"description": "x", "min_format": [69, 0], "max_format": 75}}
        content = _make_zip({"pack.mcmeta": json.dumps(mcmeta)})
        assert _normalized(content) == content

    def test_single_element_min_format_accepted(self) -> None:
        mcmeta = {"pack": {"description": "x", "min_format": [69], "max_format": 75}}
        content = _make_zip({"pack.mcmeta": json.dumps(mcmeta)})
        assert _normalized(content) == content

    def test_min_format_without_max_format_refused(self) -> None:
        mcmeta = {"pack": {"description": "x", "min_format": 69}}
        content = _make_zip({"pack.mcmeta": json.dumps(mcmeta)})
        with pytest.raises(InvalidResourcePackError, match="invalid pack.mcmeta"):
            _normalized(content)


class TestFolderWrappedSingleLevel:
    def test_prefix_stripped(self) -> None:
        content = _make_zip(
            {
                "SomePack/pack.mcmeta": _VALID_MCMETA,
                "SomePack/assets/minecraft/textures/block/stone.png": b"PNG",
            }
        )
        result = _normalized(content)
        with zipfile.ZipFile(io.BytesIO(result)) as zf:
            names = zf.namelist()
            assert "pack.mcmeta" in names
            assert "assets/minecraft/textures/block/stone.png" in names
            # Original prefixed entries must not be present
            assert "SomePack/pack.mcmeta" not in names


class TestDeepNested:
    def test_multi_level_prefix_stripped(self) -> None:
        content = _make_zip(
            {
                "a/b/c/pack.mcmeta": _VALID_MCMETA,
                "a/b/c/assets/test.png": b"PNG",
            }
        )
        result = _normalized(content)
        with zipfile.ZipFile(io.BytesIO(result)) as zf:
            names = zf.namelist()
            assert "pack.mcmeta" in names
            assert "assets/test.png" in names


class TestZipInZip:
    def test_inner_zip_extracted_and_used(self) -> None:
        inner = _make_zip(
            {
                "pack.mcmeta": _VALID_MCMETA,
                "assets/test.png": b"PNG",
            }
        )
        outer = _make_zip({"inner.zip": inner})
        result = _normalized(outer)
        with zipfile.ZipFile(io.BytesIO(result)) as zf:
            assert "pack.mcmeta" in zf.namelist()

    def test_zip_in_zip_nested(self) -> None:
        """Two levels of wrapping (inner-inner and inner)."""
        innermost = _make_zip(
            {
                "pack.mcmeta": _VALID_MCMETA,
                "assets/test.png": b"PNG",
            }
        )
        middle = _make_zip({"innermost.zip": innermost})
        outer = _make_zip({"middle.zip": middle})
        result = _normalized(outer)
        with zipfile.ZipFile(io.BytesIO(result)) as zf:
            assert "pack.mcmeta" in zf.namelist()

    def test_zip_in_zip_depth_exceeded(self) -> None:
        """Exceeding the depth limit of 3 raises an error."""
        z = _make_zip({"pack.mcmeta": _VALID_MCMETA})
        for i in range(4):
            z = _make_zip({f"level{i}.zip": z})
        with pytest.raises(InvalidResourcePackError, match="depth"):
            _normalized(z)


class TestNotAZip:
    def test_random_bytes_rejected(self) -> None:
        with pytest.raises(InvalidResourcePackError, match="not a valid zip"):
            _normalized(b"this is not a zip file")

    def test_empty_bytes_rejected(self) -> None:
        with pytest.raises(InvalidResourcePackError, match="not a valid zip"):
            _normalized(b"")


class TestNoPackMcmeta:
    def test_no_mcmeta_rejected(self) -> None:
        content = _make_zip({"assets/test.png": b"PNG"})
        with pytest.raises(InvalidResourcePackError, match="pack.mcmeta not found"):
            _normalized(content)


class TestInvalidPackMcmeta:
    def test_not_json(self) -> None:
        content = _make_zip({"pack.mcmeta": "not json {"})
        with pytest.raises(InvalidResourcePackError, match="invalid pack.mcmeta"):
            _normalized(content)

    def test_missing_pack_format(self) -> None:
        content = _make_zip(
            {
                "pack.mcmeta": json.dumps({"pack": {"description": "no format"}}),
            }
        )
        with pytest.raises(InvalidResourcePackError, match="invalid pack.mcmeta"):
            _normalized(content)

    def test_missing_description(self) -> None:
        """The game builds no pack from a ``pack`` object without
        ``description`` (issue #4835)."""
        content = _make_zip(
            {
                "pack.mcmeta": json.dumps({"pack": {"pack_format": 46}}),
            }
        )
        with pytest.raises(InvalidResourcePackError, match="description"):
            _normalized(content)

    def test_pack_format_not_int(self) -> None:
        content = _make_zip(
            {
                "pack.mcmeta": json.dumps({"pack": {"pack_format": "15"}}),
            }
        )
        with pytest.raises(InvalidResourcePackError, match="invalid pack.mcmeta"):
            _normalized(content)

    def test_missing_pack_key(self) -> None:
        content = _make_zip(
            {
                "pack.mcmeta": json.dumps({"other": "stuff"}),
            }
        )
        with pytest.raises(InvalidResourcePackError, match="invalid pack.mcmeta"):
            _normalized(content)


class TestMultiplePackMcmeta:
    def test_shallowest_picked(self) -> None:
        content = _make_zip(
            {
                "top/pack.mcmeta": _VALID_MCMETA,
                "top/sub/pack.mcmeta": json.dumps(
                    {"pack": {"pack_format": 1, "description": "deeper"}}
                ),
                "top/assets/test.png": b"PNG",
            }
        )
        result = _normalized(content)
        with zipfile.ZipFile(io.BytesIO(result)) as zf:
            mcmeta = json.loads(zf.read("pack.mcmeta"))
            # The shallowest (top/pack.mcmeta with format 15) should be used
            assert mcmeta["pack"]["pack_format"] == 15

    def test_ambiguous_tied_depth_rejected(self) -> None:
        content = _make_zip(
            {
                "dir_a/pack.mcmeta": _VALID_MCMETA,
                "dir_b/pack.mcmeta": _VALID_MCMETA,
            }
        )
        with pytest.raises(InvalidResourcePackError, match="ambiguous"):
            _normalized(content)


class TestZipBomb:
    def test_exceeds_decompressed_size(self) -> None:
        """Lowering the limit makes a normal zip exceed it."""
        import mc_server_dashboard_api.servers.application.resource_pack_zip as mod

        content = _make_zip(
            {
                "pack.mcmeta": _VALID_MCMETA,
                "assets/big.bin": b"x" * 1000,
            }
        )
        original = mod._MAX_DECOMPRESSED_BYTES
        mod._MAX_DECOMPRESSED_BYTES = 100  # artificially low
        try:
            with pytest.raises(InvalidResourcePackError, match="decompressed size"):
                _normalized(content)
        finally:
            mod._MAX_DECOMPRESSED_BYTES = original

    def test_repack_counts_actual_bytes(self) -> None:
        """Repacking a prefix-wrapped zip must enforce the decompressed limit.

        Before the fix, ``_repack_stripping_prefix`` called ``zf.read()``
        without any cumulative byte counting — only the header-based pre-scan
        guarded size, and it could be bypassed.  This test uses a
        prefix-wrapped zip whose total decompressed content exceeds the
        (lowered) limit and asserts the guard fires during repacking.
        """
        import mc_server_dashboard_api.servers.application.resource_pack_zip as mod

        content = _make_zip(
            {
                "SomePack/pack.mcmeta": _VALID_MCMETA,
                "SomePack/assets/big.bin": b"x" * 1000,
            }
        )
        original = mod._MAX_DECOMPRESSED_BYTES
        mod._MAX_DECOMPRESSED_BYTES = 100  # artificially low
        try:
            with pytest.raises(InvalidResourcePackError, match="decompressed size"):
                _normalized(content)
        finally:
            mod._MAX_DECOMPRESSED_BYTES = original

    def test_single_entry_bomb_caught_during_chunked_read(self) -> None:
        """A single entry larger than the limit is caught mid-read (#1252).

        With chunked reads, the size cap fires after a few 64 KiB chunks
        rather than after the full entry is decompressed into memory.
        """
        import mc_server_dashboard_api.servers.application.resource_pack_zip as mod

        # A single highly-compressible entry (200 KiB of zeros).
        big_data = b"\x00" * (200 * 1024)
        content = _make_zip(
            {
                "pack.mcmeta": _VALID_MCMETA,
                "assets/bomb.bin": big_data,
            }
        )
        original_max = mod._MAX_DECOMPRESSED_BYTES
        # Set limit below the entry size but above the chunk size (64 KiB)
        # so the check fires after a few chunks, not after full read.
        mod._MAX_DECOMPRESSED_BYTES = 100 * 1024  # 100 KiB
        try:
            with pytest.raises(InvalidResourcePackError, match="decompressed size"):
                _normalized(content)
        finally:
            mod._MAX_DECOMPRESSED_BYTES = original_max

    def test_exceeds_entry_count(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr("pack.mcmeta", _VALID_MCMETA)
            for i in range(10_001):
                zf.writestr(f"assets/file_{i}.txt", "x")
        with pytest.raises(InvalidResourcePackError, match="too many entries"):
            _normalized(buf.getvalue())

    @pytest.mark.parametrize("declared", ["every-entry", "one-entry"])
    def test_too_many_entries_are_refused_before_the_directory_is_parsed(
        self, declared: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Opening a zip builds an entry for every record in its central directory,
        # about 2.7 us each, so seconds for a crafted pack near the cap (issue
        # #3936). ``ZipFile`` reads the directory's bytes and ignores the count the
        # end record declares, so a pack whose end record declares one entry is
        # refused as well.
        from mc_server_dashboard_api.servers.application import resource_pack_zip

        monkeypatch.setattr(resource_pack_zip, "_MAX_ENTRY_COUNT", 2)
        pack = _make_zip({"pack.mcmeta": _VALID_MCMETA, "a.txt": "a", "b.txt": "b"})
        if declared == "one-entry":
            out = bytearray(pack)
            struct.pack_into("<HH", out, out.rfind(b"PK\x05\x06") + 8, 1, 1)
            pack = bytes(out)

        def opened(*args: object, **kwargs: object) -> NoReturn:
            raise AssertionError("ZipFile parsed the directory before the cap")

        monkeypatch.setattr(zipfile, "ZipFile", opened)

        with pytest.raises(InvalidResourcePackError, match="too many entries"):
            _normalized(pack)

    @pytest.mark.parametrize("method", _INFLATING_METHODS)
    def test_a_bzip2_or_lzma_member_is_refused_in_bounded_memory(
        self, method: int
    ) -> None:
        # One read of a bzip2 or LZMA member inflated all of it: this 64 MiB
        # member peaked at 141 and 149 MiB (issue #4993). The game reads a pack
        # with ``java.util.zip``, which reads neither method.
        content = io.BytesIO(_zeros_zip("big.bin", method))

        tracemalloc.start()
        try:
            with pytest.raises(
                InvalidResourcePackError, match="unsupported compression method"
            ):
                validate_and_normalize(content)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert peak < 16 * 1024 * 1024

    def test_a_pack_mcmeta_over_1_mib_is_refused_in_bounded_memory(self) -> None:
        # ``pack.mcmeta`` was read whole: this 200 KB pack, whose deflated
        # descriptor is valid JSON padded to 200 MiB, was accepted at a 600 MiB
        # peak (issue #4993).
        buf = io.BytesIO()
        with (
            zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf,
            zf.open("pack.mcmeta", "w") as out,
        ):
            out.write(_VALID_MCMETA.encode())
            for _ in range(200):
                out.write(b" " * (1024 * 1024))
        buf.seek(0)

        tracemalloc.start()
        try:
            with pytest.raises(InvalidResourcePackError, match="decompressed size"):
                validate_and_normalize(buf)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert peak < 16 * 1024 * 1024


class TestPathTraversal:
    def test_dotdot_rejected(self) -> None:
        content = _make_zip(
            {
                "pack.mcmeta": _VALID_MCMETA,
                "../etc/passwd": b"evil",
            }
        )
        with pytest.raises(InvalidResourcePackError, match="path traversal"):
            _normalized(content)

    def test_absolute_path_rejected(self) -> None:
        content = _make_zip(
            {
                "pack.mcmeta": _VALID_MCMETA,
                "/etc/passwd": b"evil",
            }
        )
        with pytest.raises(InvalidResourcePackError, match="path traversal"):
            _normalized(content)

    def test_the_member_name_is_escaped_in_the_message(self) -> None:
        # The name comes from the uploaded zip, so it may carry a control
        # character; the message escapes it (issue #3988).
        content = _make_zip(
            {
                "pack.mcmeta": _VALID_MCMETA,
                "../a\nb": b"evil",
            }
        )
        with pytest.raises(InvalidResourcePackError) as excinfo:
            _normalized(content)
        assert str(excinfo.value) == "path traversal: '../a\\nb'"
