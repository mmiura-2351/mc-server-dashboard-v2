"""Decide whether a concrete version satisfies a dependency's range.

A pure, stdlib-only predicate: no I/O, no DB, no network.

Three range dialects, selected by the depending plugin's **loader**:

* **Fabric / Quilt** -- semver-style predicates. A range is one or more
  comma- or space-separated predicates ANDed together; ``||`` separates OR
  alternatives (the manifest parser emits ``||`` for a list-valued range). Each
  predicate is one of:

  ===========  =================================================================
  ``*`` / ``""``  any version
  ``1.2.3``    exact (a bare version; ``=1.2.3`` is accepted too)
  ``>=`` ``<=`` ``>`` ``<``  comparison against the predicate version
  ``~1.2``     tilde: same major+minor, patch may rise (``>=1.2.0,<1.3.0-``)
  ``^1.2``     caret: same major (``0`` too), lower components may rise
  ``1.2.x``    x-range: any version whose given components match (also ``1.2.*``)
  ===========  =================================================================

* **Forge / NeoForge** -- Maven version-interval notation. ``[`` / ``]`` are
  inclusive bounds, ``(`` / ``)`` exclusive, an empty side is unbounded:
  ``[1.0,2.0)``, ``[1.0,)``, ``(,2.0]``, ``[1.5]`` (an exact pin). A bare version
  with no brackets is a recommendation, which any version meets. Comma-separated
  intervals are ORed (Maven's union semantics).

* **Paper** -- a Bukkit ``api-version`` minimum floor compared at
  major.minor granularity: ``1.21`` is satisfied by any ``1.21.x`` or newer
  major.minor, not by ``1.20.4``. (Bukkit ``api-version`` is the oldest server a
  plugin runs on, not an exact version.) Paper plugins carry no dependency range
  (the parser emits ``""``), so this dialect is only ever exercised by the MC
  compatibility check.

Tolerance is the contract: an empty range, ``*``, anything that does not parse
in the loader's dialect, or a range longer than ``MAX_RANGE_CHARS`` is treated
as **any** (returns ``True``). The validator must never crash on a malformed
manifest, and "I can't evaluate this" errs toward not-a-finding (the human
still sees the raw range string).

Outside the Maven dialect, and in :func:`compare_versions` for every loader,
versions are compared component-wise: each is split into dot/dash-separated
parts, numeric parts compared as integers and the rest lexically, with a missing
component treated as ``0`` so ``1.2`` == ``1.2.0``.
The Fabric / Quilt dialect first splits off a semver pre-release and ranks it
below its release, as Fabric Loader does: ``1.0.5-264`` < ``1.0.5``. Its ``~``
and ``^`` keep every pre-release of the next minor or major out, and read a
bound written with a pre-release as that version.

The Maven dialect orders versions as maven-artifact's ``ComparableVersion``
does, which Forge and NeoForge check their ranges with. It is ported from
maven-artifact 3.9.6, whose code is the same from 3.8.7 to 3.9.16; 3.8.5 and
3.8.6 differ where a qualifier follows a ``.``. Case is ignored. The known
qualifiers rank ``alpha`` < ``beta`` < ``milestone`` < ``rc`` (``cr``) <
``snapshot`` < the release (``ga``, ``final``, ``release``) < ``sp``, and any
other qualifier ranks above them all, in lexical order: ``1.0-beta`` < ``1.0``
< ``1.0a``, and ``0.5.1`` < ``0.5.1.f``. A number ranks above any qualifier in
its place: ``2.0.1`` < ``2.0.1-xyz`` < ``2.0.1-123``. ``+`` is a letter here,
not semver build metadata.
"""

from __future__ import annotations

import re
from functools import lru_cache
from itertools import zip_longest

# Loaders whose ranges use Maven interval notation; everything else (fabric,
# quilt, unknown) uses the semver-predicate dialect.
_MAVEN_LOADERS = frozenset({"forge", "neoforge"})

# Loaders whose MC-version constraint is a Bukkit ``api-version`` floor; see
# :func:`_paper_satisfies`.
_PAPER_LOADERS = frozenset({"paper"})

_COMPARATORS = ("<=", ">=", "<", ">")

# A range longer than ``MAX_RANGE_CHARS`` is not parsed. Ranges come from plugin
# manifests, a check parses the whole range, and a dependency range is checked
# once for each version of its id, so the length bounds the cost. The longest
# range measured on real jars is 94 characters. The cap holds a two-sided interval
# of two 128-character versions (``catalog_deps.MAX_VERSION_CHARS``).
MAX_RANGE_CHARS = 512


# The checklist and Resolve ask the same pair more than once.
@lru_cache(maxsize=16384)
def version_satisfies(version: str, range_spec: str, loader: str) -> bool:
    """Return whether ``version`` satisfies ``range_spec`` under ``loader``.

    ``loader`` is the depending plugin's loader (``fabric``/``quilt`` -> semver
    predicates, ``forge``/``neoforge`` -> Maven intervals). An empty/any range,
    any range that cannot be parsed in the loader's dialect, one longer than
    ``MAX_RANGE_CHARS``, or a Maven compare that nests past the recursion limit
    returns ``True`` (the documented tolerant fallback). Never raises.
    """

    if len(range_spec) > MAX_RANGE_CHARS:
        return True
    spec = range_spec.strip()
    if not spec or spec == "*":
        return True
    try:
        if loader in _PAPER_LOADERS:
            return _paper_satisfies(version.strip(), spec)
        if loader in _MAVEN_LOADERS:
            return _maven_satisfies(version.strip(), spec)
        return _semver_satisfies(version.strip(), spec)
    except (ValueError, IndexError, RecursionError):
        # Unparseable in the loader's dialect, or a version whose Maven items nest
        # deeper than the compare can recurse -> treat as "any".
        return True


_PART_SPLIT = re.compile(r"[.\-]")


# One check compares few distinct versions with many bounds.
@lru_cache(maxsize=4096)
def _components(version: str) -> tuple[object, ...]:
    """Split a version into comparable components (ints where numeric).

    Semver ``+build`` metadata is dropped first: per semver it MUST NOT affect
    precedence, and real Fabric mod versions carry it (e.g. ``0.92.2+1.20.1``).
    """

    version = version.split("+", 1)[0]
    parts: list[object] = []
    for raw in _PART_SPLIT.split(version):
        if raw == "":
            continue
        parts.append(int(raw) if raw.isdigit() else raw)
    return tuple(parts)


def compare_versions(a: str, b: str) -> int:
    """Three-way compare two version strings (-1/0/1), for highest-wins selection.

    The auto-resolver picks the compatible Modrinth version with the highest
    label with it. Labels that differ only in ``+build`` metadata compare equal.
    """

    return _compare(a, b)


def _compare(a: str, b: str) -> int:
    """Three-way compare two versions component-wise (missing component == 0).

    Numeric vs. numeric compares as integers; any string component sorts before
    a numeric one at the same position (a pre-release-ish ordering that is good
    enough for the loaders' real ranges). Returns -1/0/1.
    """

    ac = _components(a)
    bc = _components(b)
    for i in range(max(len(ac), len(bc))):
        x = ac[i] if i < len(ac) else 0
        y = bc[i] if i < len(bc) else 0
        if x == y:
            continue
        x_int = isinstance(x, int)
        y_int = isinstance(y, int)
        if x_int and y_int:
            return -1 if x < y else 1  # type: ignore[operator]
        if x_int != y_int:
            # A numeric component outranks a string one at the same position.
            return 1 if x_int else -1
        return -1 if str(x) < str(y) else 1
    return 0


# A semver numeric pre-release identifier; any other identifier is alphanumeric.
_SEMVER_NUMERIC_ID = re.compile(r"0|[1-9][0-9]*")


def _semver_compare(a: str, b: str) -> int:
    """Three-way compare two versions by semver precedence.

    As Fabric Loader's ``SemanticVersionImpl`` does: ``+build`` metadata is
    dropped first, then the text after the first ``-`` is a pre-release. The
    cores compare as in :func:`_compare`. A pre-release ranks below its release
    (``1.0.5-264`` < ``1.0.5``), and two pre-releases compare per semver 11.4.
    Returns -1/0/1.
    """

    a_core, a_dash, a_pre = a.split("+", 1)[0].partition("-")
    b_core, b_dash, b_pre = b.split("+", 1)[0].partition("-")
    cmp = _compare(a_core, b_core)
    if cmp != 0:
        return cmp
    if a_dash != b_dash:
        # Only one side is a pre-release, and it ranks below the release.
        return -1 if a_dash else 1
    return _compare_prerelease(a_pre, b_pre) if a_dash else 0


def _compare_prerelease(a: str, b: str) -> int:
    """Compare two pre-releases identifier by identifier (semver 11.4).

    Numeric identifiers compare as integers and rank below alphanumeric ones,
    which compare lexically; when every shared identifier is equal, the longer
    pre-release ranks higher. An empty pre-release (a bound written ``1.0.5-``)
    has no identifiers, so it ranks lowest, as in Fabric Loader. Returns -1/0/1.
    """

    a_ids = a.split(".") if a else []
    b_ids = b.split(".") if b else []
    for x, y in zip(a_ids, b_ids):
        if x == y:
            continue
        x_num = _SEMVER_NUMERIC_ID.fullmatch(x) is not None
        y_num = _SEMVER_NUMERIC_ID.fullmatch(y) is not None
        if x_num and y_num:
            return -1 if int(x) < int(y) else 1
        if x_num != y_num:
            return -1 if x_num else 1
        return -1 if x < y else 1
    return (len(a_ids) > len(b_ids)) - (len(a_ids) < len(b_ids))


def _semver_satisfies(version: str, spec: str) -> bool:
    """Evaluate a Fabric/Quilt range: ``||``-separated OR of ANDed predicates."""

    for alternative in spec.split("||"):
        predicates = [p for p in re.split(r"[,\s]+", alternative.strip()) if p]
        if not predicates:
            # An empty alternative (e.g. trailing ``||``) means "any".
            return True
        if all(_semver_predicate(version, p) for p in predicates):
            return True
    return False


def _semver_predicate(version: str, predicate: str) -> bool:
    if predicate in ("*", ""):
        return True
    for comp in _COMPARATORS:
        if predicate.startswith(comp):
            bound = predicate[len(comp) :].strip()
            return _compare_op(comp, _semver_compare(version, bound))
    if predicate.startswith("~"):
        return _tilde(version, predicate[1:].strip())
    if predicate.startswith("^"):
        return _caret(version, predicate[1:].strip())
    target = predicate[1:].strip() if predicate.startswith("=") else predicate
    if _is_x_range(target):
        return _x_range(version, target)
    return _semver_compare(version, target) == 0


def _compare_op(comp: str, cmp: int) -> bool:
    if comp == ">=":
        return cmp >= 0
    if comp == "<=":
        return cmp <= 0
    if comp == ">":
        return cmp > 0
    return cmp < 0  # "<"


def _is_x_range(target: str) -> bool:
    return any(part in ("x", "X", "*") for part in target.split("."))


def _x_range(version: str, target: str) -> bool:
    """Match an ``x``-range: every non-wildcard component must equal the version."""

    vt = version.split(".")
    for i, part in enumerate(target.split(".")):
        if part in ("x", "X", "*"):
            continue
        if i >= len(vt) or vt[i] != part:
            return False
    return True


def _release(version: str) -> str:
    """``version`` without its ``+build`` metadata and its ``-`` pre-release."""

    return version.split("+", 1)[0].partition("-")[0]


def _tilde(version: str, target: str) -> bool:
    """``~1.2.3`` allows patch-level changes; ``~1`` reads as ``~1.0``."""

    parts = [p for p in _release(target).split(".") if p != ""]
    if not parts:
        raise ValueError("empty tilde target")
    lower = target
    if len(parts) >= 2:
        upper = f"{parts[0]}.{int(parts[1]) + 1}"
    else:
        # Fabric Loader reads a missing minor as 0, so ``~1`` is ``1.0.x``.
        upper = f"{int(parts[0])}.1"
    # The upper bound tests the release alone, so every pre-release of
    # ``1.3`` is outside ``~1.2.3``, as in Fabric Loader, which requires the
    # same major and minor.
    return (
        _semver_compare(version, lower) >= 0 and _compare(_release(version), upper) < 0
    )


def _caret(version: str, target: str) -> bool:
    """``^1.2.3`` allows changes that keep the major, ``0`` included."""

    parts = [int(p) for p in _release(target).split(".") if p != ""]
    if not parts:
        raise ValueError("empty caret target")
    # Fabric Loader requires the same major whatever it is, so ``^0.2.3``
    # accepts ``0.9.0``.
    upper = str(parts[0] + 1)
    # The upper bound tests the release alone, so every pre-release of ``2``
    # is outside ``^1.2.3``, as in Fabric Loader, which requires the same
    # major.
    return (
        _semver_compare(version, target) >= 0 and _compare(_release(version), upper) < 0
    )


def _paper_satisfies(version: str, spec: str) -> bool:
    """Evaluate a Bukkit ``api-version`` as a major.minor minimum floor.

    A plugin's ``api-version: 1.21`` is the *oldest* server it runs on: a server at
    any ``1.21.x`` or any newer major.minor satisfies it; ``1.20.4`` does not.
    """

    return _major_minor(version) >= _major_minor(spec)


def _major_minor(version: str) -> tuple[int, int]:
    """The (major, minor) of a version as ints; a missing minor is ``0``."""

    parts = _components(version)
    major = parts[0] if parts and isinstance(parts[0], int) else 0
    minor = parts[1] if len(parts) > 1 and isinstance(parts[1], int) else 0
    return (major, minor)


def _maven_satisfies(version: str, spec: str) -> bool:
    """Evaluate Maven interval notation; comma-joined intervals are ORed."""

    intervals = _split_maven_intervals(spec)
    if not intervals:
        return True
    any_parsed = False
    for token in intervals:
        try:
            if _maven_interval(version, token):
                return True
            any_parsed = True
        except (ValueError, IndexError):
            continue
    if not any_parsed:
        # Every token was unparseable -> re-raise so the outer fallback fires.
        raise ValueError(f"no parseable maven interval in: {spec!r}")
    return False


def _split_maven_intervals(spec: str) -> list[str]:
    """Split on commas that separate intervals, not commas inside brackets."""

    tokens: list[str] = []
    depth = 0
    current = ""
    for ch in spec:
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        if ch == "," and depth == 0:
            tokens.append(current)
            current = ""
            continue
        current += ch
    tokens.append(current)
    return [t.strip() for t in tokens if t.strip()]


def _maven_interval(version: str, token: str) -> bool:
    if token[0] in "[(" or token[-1] in "])":
        if not (token[0] in "[(" and token[-1] in "])"):
            # An unbalanced bracket (``[broken``) is unparseable -> any.
            raise ValueError(f"unbalanced maven interval: {token!r}")
    else:
        # A bare version is Maven's recommendation: any version is accepted.
        return True

    lower_inclusive = token[0] == "["
    upper_inclusive = token[-1] == "]"
    inner = token[1:-1]
    if "," not in inner:
        # ``[1.5]`` -- a single bracketed value is an exact pin.
        bound = inner.strip()
        return bool(bound) and _maven_compare(version, bound) == 0

    low, high = (part.strip() for part in inner.split(",", 1))
    if low:
        cmp = _maven_compare(version, low)
        if cmp < 0 or (cmp == 0 and not lower_inclusive):
            return False
    if high:
        cmp = _maven_compare(version, high)
        if cmp > 0 or (cmp == 0 and not upper_inclusive):
            return False
    return True


# maven-artifact's ``ComparableVersion`` ranks the qualifiers it knows in this
# order; the empty one is the release.
_MAVEN_QUALIFIERS = ("alpha", "beta", "milestone", "rc", "snapshot", "", "sp")
_MAVEN_ALIASES = {"ga": "", "final": "", "release": "", "cr": "rc"}
# A one-letter qualifier directly followed by a digit: ``1a1`` is ``1-alpha-1``.
_MAVEN_SHORT_QUALIFIERS = {"a": "alpha", "b": "beta", "m": "milestone"}

# A run of digits, a qualifier, or a sublist.
type _MavenItem = int | str | tuple[_MavenItem, ...]


def _maven_compare(a: str, b: str) -> int:
    """Three-way compare two versions as maven-artifact's ``ComparableVersion``.

    Returns -1/0/1.
    """

    return _maven_item_compare(_maven_items(a), _maven_items(b))


# One check compares few distinct versions with many bounds.
@lru_cache(maxsize=4096)
def _maven_items(version: str) -> tuple[_MavenItem, ...]:
    """Parse a version into items as ``ComparableVersion.parseVersion`` does.

    A ``-`` and a switch between digits and letters open a sublist. So does a
    qualifier that runs into a digit or ends the version after other items of
    its list, as if a ``-`` came before it. Each list then drops its trailing
    ``0``s, release qualifiers and empty sublists. Python's ``int`` stands for
    Java's int, long and BigInteger items, which Maven ranks by type before
    value; that differs only for a run of ten or more digits that are all zeros,
    which Maven ranks above every shorter number.
    """

    version = version.lower()
    # The items of each open list, outermost first. A list's sublist is its
    # last item, added when the lists are frozen.
    levels: list[list[_MavenItem]] = [[]]
    is_digit = False
    start = 0
    for i, char in enumerate(version):
        if char in ".-":
            levels[-1].append(
                _maven_item(version[start:i], is_digit) if i > start else 0
            )
            start = i + 1
            if char == "-":
                levels.append([])
        elif char.isdecimal():
            if not is_digit and i > start:
                if levels[-1]:
                    levels.append([])
                levels[-1].append(
                    _maven_qualifier(version[start:i], followed_by_digit=True)
                )
                start = i
                levels.append([])
            is_digit = True
        else:
            if is_digit and i > start:
                levels[-1].append(_maven_item(version[start:i], True))
                start = i
                levels.append([])
            is_digit = False
    if len(version) > start:
        if not is_digit and levels[-1]:
            levels.append([])
        levels[-1].append(_maven_item(version[start:], is_digit))

    # Innermost first, as Maven normalizes them.
    frozen: tuple[_MavenItem, ...] = ()
    for depth, items in enumerate(reversed(levels)):
        if depth:
            items.append(frozen)
        for i in range(len(items) - 1, -1, -1):
            if not items[i]:
                # ``0``, the release qualifier ``""`` or an empty sublist.
                del items[i]
            elif not isinstance(items[i], tuple):
                break
        frozen = tuple(items)
    return frozen


def _maven_item(text: str, is_digit: bool) -> int | str:
    return int(text) if is_digit else _maven_qualifier(text, followed_by_digit=False)


def _maven_qualifier(text: str, *, followed_by_digit: bool) -> str:
    if followed_by_digit and len(text) == 1:
        text = _MAVEN_SHORT_QUALIFIERS.get(text, text)
    return _MAVEN_ALIASES.get(text, text)


def _maven_qualifier_key(qualifier: str) -> tuple[int, str]:
    """A known qualifier by its rank, then any other one in lexical order."""

    if qualifier in _MAVEN_QUALIFIERS:
        return (_MAVEN_QUALIFIERS.index(qualifier), "")
    return (len(_MAVEN_QUALIFIERS), qualifier)


def _maven_item_compare(x: _MavenItem, y: _MavenItem | None) -> int:
    """Compare item ``x`` with item ``y``, or with no item when ``y`` is ``None``.

    As ``ComparableVersion``'s items do: a number ranks above a qualifier and a
    sublist, and a sublist above a qualifier. No item is ``0`` to a number, the
    release to a qualifier, and to a sublist each of its items in turn against
    no item. Returns -1/0/1.
    """

    if isinstance(x, int):
        if y is None:
            return 1 if x else 0
        if isinstance(y, int):
            return (x > y) - (x < y)
        return 1
    if isinstance(x, str):
        if y is None:
            y = ""
        if isinstance(y, str):
            x_key = _maven_qualifier_key(x)
            y_key = _maven_qualifier_key(y)
            return (x_key > y_key) - (x_key < y_key)
        return -1
    if y is None:
        for item in x:
            result = _maven_item_compare(item, None)
            if result:
                return result
        return 0
    if isinstance(y, int):
        return -1
    if isinstance(y, str):
        return 1
    for left, right in zip_longest(x, y):
        if left is None:
            result = -_maven_item_compare(right, None)
        else:
            result = _maven_item_compare(left, right)
        if result:
            return result
    return 0
