"""Upload display names, sent the way an attacker can send them (issues #3922, #3957).

Every multipart upload that takes a ``display_name`` form field (the
resource-pack upload and the plugin upload) is tested against the same shapes,
sent as raw bytes through :func:`tests.servers.upload_filenames.post_raw_upload`.
"""

from __future__ import annotations

import pytest


def refused_display_names() -> list[object]:
    """``(display_name, charset)`` pairs no upload may store."""

    return [
        pytest.param(b"a\x00b", None, id="nul"),
        pytest.param(b"a\nb", None, id="lf"),
        pytest.param(b"a\x1b[2Jb", None, id="esc"),
        pytest.param(b"a\x7fb", None, id="del"),
        pytest.param("a\x85b".encode(), None, id="c1"),
        # A lone surrogate has no UTF-8 encoding, so the row could not be
        # stored; a declared charset decodes one.
        pytest.param(b"a+2AA-b", "utf-7", id="lone-surrogate"),
        # The line and paragraph separators (Unicode ``Zl`` and ``Zp``) break the
        # line the name is shown on, as a control character does (issue #3988).
        pytest.param("a\u2028b".encode(), None, id="u+2028"),
        pytest.param("a\u2029b".encode(), None, id="u+2029"),
        pytest.param(b"   ", None, id="blank"),
        # A name with no character outside the format characters (Unicode
        # ``Cf``) and the spaces and separators (``Zs``, ``Zl``, ``Zp``) renders
        # as empty, so it is refused as a blank one is (issue #4002).
        pytest.param("\u200b".encode(), None, id="u+200b"),
        pytest.param("\u200b\u3000\ufeff".encode(), None, id="cf-and-zs"),
        pytest.param(("x" * 201).encode(), None, id="201-characters"),
    ]


def accepted_display_names() -> list[object]:
    """``(display_name, stored)`` pairs: what an upload sends, and what it stores."""

    return [
        pytest.param("My Pack", "My Pack", id="ascii"),
        pytest.param("パック\u3000二", "パック\u3000二", id="japanese"),
        pytest.param(
            "\U0001f468\u200d\U0001f469 a\u202eb",
            "\U0001f468\u200d\U0001f469 a\u202eb",
            id="zwj-and-bidi",
        ),
        # A format character inside a name stays (issue #4002).
        pytest.param(
            "\U0001f468\u200d\U0001f469",
            "\U0001f468\u200d\U0001f469",
            id="zwj-emoji",
        ),
        pytest.param("\u200bMy Pack", "\u200bMy Pack", id="u+200b-and-a-letter"),
        pytest.param("x" * 200, "x" * 200, id="200-characters"),
        pytest.param("あ" * 200, "あ" * 200, id="200-multibyte-characters"),
        # The bound is on the name as stored, after the strip.
        pytest.param("  " + "x" * 200 + "  ", "x" * 200, id="stripped"),
    ]
