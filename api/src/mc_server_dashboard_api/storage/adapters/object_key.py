"""The reversible escape of a working-set name into an object key (issue #4503).

A name is bytes: fs holds any, and ``tarfile`` decodes a byte that is not UTF-8
to a surrogate escape. An S3 key must be UTF-8, and botocore cannot encode a
surrogate into a request. So a name is escaped on its way into a key, and the
escape is undone on the way out:

- valid UTF-8 passes through, except DEL (0x7F), which becomes ``\\x7f7f``;
- every byte outside a valid UTF-8 sequence becomes DEL and its two lowercase
  hex digits, so the byte 0xFF becomes ``\\x7fff``.

``/`` is never escaped and no escape holds one, so each segment of a key is the
escaped segment of the name. Only the keys the adapter marks as escaped hold this
form (STORAGE.md Section 7.3): keys written before it hold the name as it is, DEL
included, so they are read as they are.
"""

from __future__ import annotations

import re

_ESCAPE = "\x7f"
_ESCAPED_BYTE = re.compile(_ESCAPE + "([0-9a-f]{2})")
# The surrogate escapes ``surrogateescape`` decodes the bytes 0x80-0xFF to.
_FIRST_ESCAPED, _LAST_ESCAPED = 0xDC80, 0xDCFF


def escape_key_name(name: str) -> str:
    """``name`` as an object key holds it: valid UTF-8, its bytes unchanged.

    ``name`` is read as its bytes (``surrogateescape``), so a surrogate escape
    pair that spells a UTF-8 character is that character.
    """

    text = name.encode("utf-8", "surrogateescape").decode("utf-8", "surrogateescape")
    return "".join(_escaped(char) for char in text)


def unescape_key_name(key_name: str) -> str | None:
    """The name a key holds, or ``None`` when its escapes are not canonical.

    Canonical means :func:`escape_key_name` writes it: a DEL that starts no
    escape, uppercase hex, an escaped byte that is valid UTF-8, or an escaped
    ASCII byte other than DEL is not.
    """

    # A key holds no surrogate, so one without DEL is its own name. Most are,
    # and a listing decodes every key it returns.
    if _ESCAPE not in key_name:
        return key_name
    name = _ESCAPED_BYTE.sub(_unescaped, key_name)
    return name if escape_key_name(name) == key_name else None


def _escaped(char: str) -> str:
    code = ord(char)
    if char == _ESCAPE:
        return _ESCAPE + "7f"
    if _FIRST_ESCAPED <= code <= _LAST_ESCAPED:
        return f"{_ESCAPE}{code - 0xDC00:02x}"
    return char


def _unescaped(match: re.Match[str]) -> str:
    byte = int(match.group(1), 16)
    return chr(byte) if byte < 0x80 else chr(0xDC00 + byte)
