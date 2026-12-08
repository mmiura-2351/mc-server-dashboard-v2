"""Parse a single-range HTTP ``Range`` request header (RFC 9110 Section 14.2).

A backup archive is multi-GB, so an interrupted download must be resumable
rather than restartable (issue #2372). Resumption is a ``Range: bytes=N-``
request, which the download edge answers with ``206`` over a ranged read of the
stored bytes.

**One range only.** A multi-range request (``bytes=0-99,200-299``) would need a
``multipart/byteranges`` body for a gain no download client asks for, so it is
served as if ``Range`` were absent — explicitly allowed by RFC 9110 Section
14.2 ("An origin server MUST ignore a Range header field that contains a range
unit it does not understand" and, for a valid but unhandled set, may simply
respond with the full representation).

The three outcomes a caller must handle:

* ``None`` — serve the whole representation (``200``). Either no ``Range`` was
  sent, or it was unusable: an unknown unit, a malformed spec, an inverted
  ``last < first``, or a multi-range set. RFC 9110 requires an invalid
  ``Range`` to be ignored, not rejected.
* a :class:`ByteRange` — serve exactly those inclusive byte positions (``206``).
* :class:`RangeNotSatisfiableError` — the first position lies at or past the end
  of the representation, or a zero-length suffix was asked for (``416``).
"""

from __future__ import annotations

from typing import Final, NamedTuple


class RangeNotSatisfiableError(Exception):
    """The requested range lies entirely outside the representation (``416``)."""


class ByteRange(NamedTuple):
    """An inclusive byte-position range, resolved against a known size."""

    start: int
    end: int

    @property
    def length(self) -> int:
        """The byte count the range covers — both endpoints included."""

        return self.end - self.start + 1


def parse_byte_range(header: str | None, *, size: int) -> ByteRange | None:
    """Resolve a ``Range`` header value against a representation of ``size`` bytes.

    Returns ``None`` when the whole representation is to be served, a
    :class:`ByteRange` clamped to ``size``, or raises
    :class:`RangeNotSatisfiableError`.
    """

    if header is None:
        return None
    unit, sep, spec = header.strip().partition("=")
    if not sep or unit.strip().lower() != "bytes":
        return None
    spec = spec.strip()
    if "," in spec:
        # A multi-range set: answered with the full representation (see above).
        return None
    first, sep, last = spec.partition("-")
    if not sep:
        return None
    first, last = first.strip(), last.strip()
    if not first:
        return _suffix_range(last, size)
    if not _is_digits(first) or (last and not _is_digits(last)):
        return None
    start = _position(first)
    if last and _position(last) < start:
        # An inverted spec is invalid, not unsatisfiable: ignore it (RFC 9110
        # Section 14.1.1) rather than answering 416. Only an explicit last
        # position can be inverted — an open-ended ``bytes=N-`` derives its end
        # from the size, and a start past the end is unsatisfiable, not invalid.
        return None
    if start >= size:
        raise RangeNotSatisfiableError(f"first byte {start} of {size}")
    end = size - 1 if not last else min(_position(last), size - 1)
    return ByteRange(start, end)


# The most significant digits a position is read with. No representation comes
# near 10**20 bytes, and ``int()`` refuses a string of more than 4,300 digits
# (CPython's ``sys.get_int_max_str_digits``), which the grammar's ``1*DIGIT``
# does not bound: such a ``Range`` raised ``ValueError``, a 500 (issue #4521).
_MAX_POSITION_DIGITS: Final = 20


def _position(digits: str) -> int:
    """``digits`` as a byte position, however many there are.

    Leading zeros are dropped first. A position with more significant digits
    than :data:`_MAX_POSITION_DIGITS` lies past the end of any representation,
    so it is read as ``10**20``, which is past it too and above every shorter
    position: a first position that long is unsatisfiable, and a last position
    or a suffix that long reaches the end, as any other past the end does.
    """

    significant = digits.lstrip("0")
    if len(significant) > _MAX_POSITION_DIGITS:
        return 10**_MAX_POSITION_DIGITS
    return int(significant or "0")


def _is_digits(value: str) -> bool:
    """Is ``value`` one or more of the grammar's bare ``DIGIT``s (``0``-``9``)?

    Neither ``int()`` nor ``str.isdigit()`` alone says this, and each is wrong in
    a different direction. ``int()`` also accepts ``+5``, surrounding whitespace,
    and non-ASCII digits. ``str.isdigit()`` accepts characters ``int()`` then
    refuses (``'²'.isdigit()`` is true; ``int('²')`` raises) — and ``²`` is a
    latin-1 byte, so it is valid ``obs-text`` in a field value and arrives here
    intact through header parsing. Testing with ``isdigit`` alone would therefore
    let ``bytes=²-5`` raise ``ValueError`` out of this module (a 500 at the edge,
    which catches only :class:`RangeNotSatisfiableError`) and would serve
    ``bytes=５-９`` a ``206`` off fullwidth digits. Both must simply be ignored.
    """

    return value.isascii() and value.isdigit()


def _suffix_range(last: str, size: int) -> ByteRange | None:
    """Resolve ``bytes=-N`` — the final ``N`` bytes of the representation."""

    if not _is_digits(last):
        return None
    suffix = _position(last)
    if suffix == 0 or size == 0:
        # Zero bytes can never be satisfied, and neither can any range over an
        # empty representation (RFC 9110 Section 14.1.2).
        raise RangeNotSatisfiableError(f"suffix {suffix} of {size}")
    return ByteRange(max(0, size - suffix), size - 1)
