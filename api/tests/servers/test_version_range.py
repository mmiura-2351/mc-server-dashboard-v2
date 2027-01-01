"""Unit tests for the version-range satisfaction predicate.

Both dialects: Fabric/Quilt semver predicates (comparisons, tilde, caret, x-ranges,
AND/OR combinations) and Forge/NeoForge Maven intervals, plus the tolerant
any/empty/unparseable fallback.
"""

from __future__ import annotations

import itertools

import pytest

from mc_server_dashboard_api.servers.application.version_range import version_satisfies


class TestAnyAndFallback:
    @pytest.mark.parametrize("loader", ["fabric", "quilt", "forge", "neoforge"])
    @pytest.mark.parametrize("spec", ["", "  ", "*"])
    def test_empty_or_star_is_any(self, loader: str, spec: str) -> None:
        assert version_satisfies("1.2.3", spec, loader) is True

    def test_unparseable_semver_is_any(self) -> None:
        # Garbage that no predicate branch accepts -> tolerant True.
        assert version_satisfies("1.0.0", ">=not.a.version", "fabric") is True

    def test_unparseable_maven_is_any(self) -> None:
        assert version_satisfies("1.0.0", "[broken", "forge") is True

    def test_never_raises_on_weird_input(self) -> None:
        assert version_satisfies("", "~", "fabric") is True
        assert version_satisfies("1", "^", "fabric") is True
        # Maven items nested past the recursion limit.
        assert version_satisfies("0ga" * 700 + "1", "[0,)", "forge") is True


class TestSemver:
    @pytest.mark.parametrize(
        ("version", "spec", "expected"),
        [
            pytest.param("1.20.1", ">=1.20", True, id="greater-equal-newer"),
            pytest.param("1.19.4", ">=1.20", False, id="greater-equal-older"),
            pytest.param("1.20.0", ">=1.20", True, id="greater-equal-boundary"),
            pytest.param("1.20.0", ">1.20", False, id="greater-than-boundary"),
            pytest.param("1.20.1", ">1.20", True, id="greater-than-newer"),
            pytest.param("1.19.9", "<1.20", True, id="less-than-older"),
            pytest.param("1.20.0", "<1.20", False, id="less-than-boundary"),
            pytest.param("1.20.0", "<=1.20", True, id="less-equal-boundary"),
            pytest.param("1.20.1", "<=1.20", False, id="less-equal-newer"),
            pytest.param("1.20", "=1.20", True, id="explicit-equality"),
            pytest.param("1.20.0", "1.20", True, id="implicit-equality-zero-patch"),
            pytest.param("1.21", "1.20", False, id="implicit-equality-different-minor"),
            pytest.param("1.2.3", "~1.2.3", True, id="tilde-exact"),
            pytest.param("1.2.9", "~1.2.3", True, id="tilde-patch"),
            pytest.param("1.3.0", "~1.2.3", False, id="tilde-next-minor"),
            pytest.param("1.2.0", "~1.2", True, id="tilde-short-boundary"),
            pytest.param("1.2.9", "~1.2", True, id="tilde-short-patch"),
            pytest.param("1.3.0", "~1.2", False, id="tilde-short-next-minor"),
            pytest.param("1.1.0", "~1.2", False, id="tilde-short-previous-minor"),
            pytest.param("1.2.3", "^1.2.3", True, id="caret-exact"),
            pytest.param("1.9.0", "^1.2.3", True, id="caret-same-major"),
            pytest.param("2.0.0", "^1.2.3", False, id="caret-next-major"),
            pytest.param("1.0.0", "^1", True, id="caret-short-boundary"),
            pytest.param("1.9.9", "^1", True, id="caret-short-same-major"),
            pytest.param("2.0.0", "^1", False, id="caret-short-next-major"),
            pytest.param("0.2.3", "^0.2.3", True, id="caret-zero-exact"),
            pytest.param("0.3.0", "^0.2.3", True, id="caret-zero-next-minor"),
            pytest.param("1.2.0", "1.2.x", True, id="x-range-boundary"),
            pytest.param("1.2.9", "1.2.x", True, id="x-range-patch"),
            pytest.param("1.3.0", "1.2.x", False, id="x-range-next-minor"),
            pytest.param("1.2.0", "1.2.*", True, id="star-range-boundary"),
            pytest.param("1.5.0", "1.x", True, id="x-range-major"),
            pytest.param("2.0.0", "1.x", False, id="x-range-next-major"),
            # Semver ``+build`` metadata does not affect precedence.
            pytest.param(
                "1.0.0+build", ">=1.0.0", True, id="build-metadata-comparison"
            ),
            pytest.param(
                "0.92.2+1.20.1", "=0.92.2", True, id="build-metadata-equality"
            ),
            pytest.param(
                "0.92.2+1.20.1", "0.92.2", True, id="build-metadata-implicit-equality"
            ),
            pytest.param(
                "0.92.2+1.20.1", ">=0.92.0", True, id="build-metadata-fabric-range"
            ),
            pytest.param(
                "0.11.2+build.123", ">=0.11.0", True, id="build-metadata-generic-range"
            ),
            pytest.param(
                "0.91.0+x", ">=0.92.0", False, id="build-metadata-out-of-range"
            ),
            # A semver pre-release ranks below its release.
            pytest.param(
                "1.0.5", ">=1.0.5-264", True, id="release-above-its-prerelease"
            ),
            pytest.param(
                "1.0.5+1.20.1.build.264",
                ">=1.0.5-264",
                True,
                id="release-with-build-metadata-above-its-prerelease",
            ),
            pytest.param(
                "1.0.5-263", ">=1.0.5-264", False, id="prerelease-numeric-order"
            ),
            # An empty pre-release (``X-``) has no identifiers and ranks lowest.
            pytest.param(
                "1.0.5-264", ">=1.0.5-", True, id="empty-prerelease-ranks-lowest"
            ),
            # ``~`` and ``^`` keep a pre-release of the next minor or major out,
            # and read a pre-release bound as that version.
            pytest.param(
                "1.3.0-beta", "~1.2.3", False, id="tilde-next-minor-prerelease"
            ),
            pytest.param(
                "2.0.0-beta", "^1.2.3", False, id="caret-next-major-prerelease"
            ),
            pytest.param("1.0.5", "~1.1-0", False, id="tilde-prerelease-bound"),
            # ``^`` keeps the major, 0 included, and ``~1`` reads as ``~1.0``,
            # as in Fabric Loader.
            pytest.param(
                "0.92.2+1.20.1", "^0.90.0", True, id="caret-zero-major-later-minor"
            ),
            pytest.param(
                "0.116.0+1.21.1",
                "^0.102.0+1.21.1",
                True,
                id="caret-zero-major-build-metadata-bound",
            ),
            pytest.param(
                "1.5.0", "~1+1.20.1", False, id="tilde-one-component-build-metadata"
            ),
            pytest.param("1.5.0", "~1", False, id="tilde-one-component-next-minor"),
            pytest.param("1.0.5", "~1", True, id="tilde-one-component-patch"),
        ],
    )
    def test_predicates(self, version: str, spec: str, expected: bool) -> None:
        assert version_satisfies(version, spec, "fabric") is expected


class TestSemverCombinations:
    def test_and_with_comma(self) -> None:
        assert version_satisfies("1.20.1", ">=1.20,<1.21", "fabric") is True
        assert version_satisfies("1.21.0", ">=1.20,<1.21", "fabric") is False

    def test_and_with_space(self) -> None:
        assert version_satisfies("1.20.1", ">=1.20 <1.21", "fabric") is True
        assert version_satisfies("1.19.0", ">=1.20 <1.21", "fabric") is False

    def test_or_with_double_pipe(self) -> None:
        # The manifest parser joins a list-valued range with `` || ``.
        assert version_satisfies("1.18.0", ">=1.20 || 1.18.x", "fabric") is True
        assert version_satisfies("1.20.1", ">=1.20 || 1.18.x", "fabric") is True
        assert version_satisfies("1.19.0", ">=1.20 || 1.18.x", "fabric") is False

    def test_quilt_uses_semver_dialect(self) -> None:
        assert version_satisfies("1.5.0", ">=1.0", "quilt") is True
        assert version_satisfies("0.9.0", ">=1.0", "quilt") is False


_MAVEN_QUALIFIER_ORDER = [
    "1-alpha2snapshot",
    "1-alpha2",
    "1-alpha-123",
    "1-beta-2",
    "1-beta123",
    "1-m2",
    "1-m11",
    "1-rc",
    "1-cr2",
    "1-rc123",
    "1-SNAPSHOT",
    "1",
    "1-sp",
    "1-sp2",
    "1-sp123",
    "1-abc",
    "1-def",
    "1-pom-1",
    "1-1-snapshot",
    "1-1",
    "1-2",
    "1-123",
]
_MAVEN_NUMBER_ORDER = [
    "2.0",
    "2.0.a",
    "2-1",
    "2.0.2",
    "2.0.123",
    "2.1.0",
    "2.1-a",
    "2.1b",
    "2.1-c",
    "2.1-1",
    "2.1.0.1",
    "2.2",
    "2.123",
    "11.a2",
    "11.a11",
    "11.b2",
    "11.b11",
    "11.m2",
    "11.m11",
    "11",
    "11.a",
    "11b",
    "11c",
    "11m",
]
_MAVEN_QUALIFIERS_AFTER_A_DOT = [
    "abc",
    "alpha",
    "a",
    "beta",
    "b",
    "def",
    "milestone",
    "m",
    "RC",
]

# Forge and NeoForge order versions with maven-artifact. Each list holds pairs
# from maven-artifact 3.9.6's ComparableVersionTest, then pairs compared by
# running maven-artifact 3.9.6.
_MAVEN_ORDERED = [
    *itertools.combinations(_MAVEN_QUALIFIER_ORDER, 2),
    *itertools.combinations(_MAVEN_NUMBER_ORDER, 2),
    ("1", "2"),
    ("1.5", "2"),
    ("1", "2.5"),
    ("1.0", "1.1"),
    ("1.1", "1.2"),
    ("1.0.0", "1.1"),
    ("1.0.1", "1.1"),
    ("1.1", "1.2.0"),
    ("1.0-alpha-1", "1.0"),
    ("1.0-alpha-1", "1.0-alpha-2"),
    ("1.0-alpha-1", "1.0-beta-1"),
    ("1.0-beta-1", "1.0-SNAPSHOT"),
    ("1.0-SNAPSHOT", "1.0"),
    ("1.0-alpha-1-SNAPSHOT", "1.0-alpha-1"),
    ("1.0", "1.0-1"),
    ("1.0-1", "1.0-2"),
    ("1.0.0", "1.0-1"),
    ("2.0-1", "2.0.1"),
    ("2.0.1-klm", "2.0.1-lmn"),
    ("2.0.1", "2.0.1-xyz"),
    ("2.0.1", "2.0.1-123"),
    ("2.0.1-xyz", "2.0.1-123"),
    ("6.1.0rc3", "6.1.0"),
    ("6.1.0rc3", "6.1H.5-beta"),
    ("6.1.0", "6.1H.5-beta"),
    ("20190126.230843", "1234567890.12345"),
    ("1234567890.12345", "123456789012345.1H.5-beta"),
    ("20190126.230843", "123456789012345.1H.5-beta"),
    ("123456789012345.1H.5-beta", "12345678901234567890.1H.5-beta"),
    ("1234567890.12345", "12345678901234567890.1H.5-beta"),
    ("20190126.230843", "12345678901234567890.1H.5-beta"),
    ("1-0.alpha", "1"),
    ("1-0.beta", "1"),
    ("1-0.alpha", "1-0.beta"),
    *((f"1.0.0.{x}1", f"1.0.0-{x}2") for x in _MAVEN_QUALIFIERS_AFTER_A_DOT),
    ("2.0.0", "2.0.0+mc1.21"),
    ("0.5.1.e", "0.5.1.f"),
    ("1.20.1-0.5.1", "1.20.1-0.5.1.f"),
    ("1.21", "1.21-pre1"),
    ("1.20.5-rc1", "1.20.5"),
]
_MAVEN_EQUAL = [
    ("1", "1.0"),
    ("1", "1.0.0"),
    ("1.0", "1.0.0"),
    ("1", "1-0"),
    ("1", "1.0-0"),
    ("1.0", "1.0-0"),
    ("1a", "1-a"),
    ("1a", "1.0-a"),
    ("1a", "1.0.0-a"),
    ("1.0a", "1-a"),
    ("1.0.0a", "1-a"),
    ("1x", "1-x"),
    ("1x", "1.0-x"),
    ("1x", "1.0.0-x"),
    ("1.0x", "1-x"),
    ("1.0.0x", "1-x"),
    ("1ga", "1"),
    ("1release", "1"),
    ("1final", "1"),
    ("1cr", "1rc"),
    ("1a1", "1-alpha-1"),
    ("1b2", "1-beta-2"),
    ("1m3", "1-milestone-3"),
    ("1X", "1x"),
    ("1A", "1a"),
    ("1B", "1b"),
    ("1M", "1m"),
    ("1Ga", "1"),
    ("1GA", "1"),
    ("1RELEASE", "1"),
    ("1RELeaSE", "1"),
    ("1Final", "1"),
    ("1FinaL", "1"),
    ("1FINAL", "1"),
    ("1Cr", "1Rc"),
    ("1cR", "1rC"),
    ("1m3", "1Milestone3"),
    ("1m3", "1MileStone3"),
    ("1m3", "1MILESTONE3"),
    *(("0" * zeros + "1", "1") for zeros in range(1, 19)),
    *(("0" * zeros, "0") for zeros in range(2, 20)),
    ("1-abcdefghijklmnopqrstuvwxyz", "1-ABCDEFGHIJKLMNOPQRSTUVWXYZ"),
    *((f"2-{x}", f"2.0.{x}") for x in _MAVEN_QUALIFIERS_AFTER_A_DOT),
    *((f"2-{x}", f"2.0.0.{x}") for x in _MAVEN_QUALIFIERS_AFTER_A_DOT),
    *((f"2.0.{x}", f"2.0.0.{x}") for x in _MAVEN_QUALIFIERS_AFTER_A_DOT),
    ("1.0.0.RELEASE", "1.0.0"),
]


def _placement(version: str, bound: str) -> tuple[bool, bool, bool]:
    """Whether a Forge range puts ``version`` below, at, or above ``bound``."""

    return (
        version_satisfies(version, f"(,{bound})", "forge"),
        version_satisfies(version, f"[{bound}]", "forge"),
        version_satisfies(version, f"({bound},)", "forge"),
    )


class TestMavenIntervals:
    @pytest.mark.parametrize(
        ("version", "spec", "expected"),
        [
            ("1.5", "[1,2)", True),
            ("1.0", "[1,2)", True),
            ("2.0", "[1,2)", False),
            ("0.9", "[1,2)", False),
            ("1.0", "(1,2)", False),
            ("2.0", "(1,2]", True),
            ("5.0", "[1,)", True),
            ("0.5", "[1,)", False),
            ("1.0", "(,2]", True),
            ("2.0", "(,2]", True),
            ("2.1", "(,2]", False),
            ("1.5", "[1.5]", True),
            ("1.6", "[1.5]", False),
            # Maven ranks ``-264`` after its release, unlike semver.
            ("1.0.5", "[1.0.5-264,)", False),
            # A qualifier Maven does not know ranks above the release, and a
            # known pre-release qualifier below it.
            ("0.5.1.f", "[0.5.1,)", True),
            ("1.0a", "[1.0,)", True),
            ("11.0.99-forge", "[11.0.99,)", True),
            ("0.5.1.f", "(,0.5.1]", False),
            ("1.0-beta", "[1.0,)", False),
        ],
    )
    def test_intervals(self, version: str, spec: str, expected: bool) -> None:
        assert version_satisfies(version, spec, "forge") is expected

    @pytest.mark.parametrize(("lower", "higher"), _MAVEN_ORDERED)
    def test_intervals_order_versions_as_maven_artifact(
        self, lower: str, higher: str
    ) -> None:
        assert _placement(lower, higher) == (True, False, False)
        assert _placement(higher, lower) == (False, False, True)

    @pytest.mark.parametrize(("a", "b"), _MAVEN_EQUAL)
    def test_intervals_equate_versions_as_maven_artifact(self, a: str, b: str) -> None:
        assert _placement(a, b) == (False, True, False)
        assert _placement(b, a) == (False, True, False)

    def test_a_bare_version_accepts_any_version(self) -> None:
        # Maven's recommended version, unlike the pin ``[36.2.0]``.
        assert version_satisfies("36.2.1", "36.2.0", "forge") is True
        assert version_satisfies("36.2.1", "[36.2.0]", "forge") is False

    def test_union_of_intervals(self) -> None:
        # Maven comma-joins intervals as a union (OR).
        assert version_satisfies("1.5", "[1,2),[3,4)", "neoforge") is True
        assert version_satisfies("3.5", "[1,2),[3,4)", "neoforge") is True
        assert version_satisfies("2.5", "[1,2),[3,4)", "neoforge") is False

    def test_neoforge_uses_maven_dialect(self) -> None:
        assert version_satisfies("20.4.100", "[20.4,)", "neoforge") is True
        assert version_satisfies("20.3.0", "[20.4,)", "neoforge") is False

    def test_malformed_token_in_union_does_not_widen_range(self) -> None:
        # A garbage token should be ignored, not widen the range to "any".
        assert version_satisfies("2.5", "[1,2),[garbage", "forge") is False

    def test_valid_token_matches_despite_malformed_sibling(self) -> None:
        assert version_satisfies("1.5", "[1,2),[garbage", "forge") is True

    def test_all_tokens_malformed_falls_back_to_any(self) -> None:
        assert version_satisfies("1.0", "[garbage", "forge") is True

    def test_normal_maven_range_still_works(self) -> None:
        assert version_satisfies("1.0", "[1,2)", "forge") is True
        assert version_satisfies("3.0", "[1,2)", "forge") is False


class TestPaperApiVersionFloor:
    # A Bukkit ``api-version`` is a major.minor minimum floor, not an exact
    # version: any patch of the declared minor (or any newer minor) satisfies it.
    @pytest.mark.parametrize(
        ("version", "spec", "expected"),
        [
            ("1.21.1", "1.21", True),
            ("1.21.0", "1.21", True),
            ("1.21", "1.21", True),
            ("1.20.4", "1.21", False),
            ("1.22", "1.21", True),
            ("1.22.3", "1.21", True),
            ("2.0", "1.21", True),
        ],
    )
    def test_floor(self, version: str, spec: str, expected: bool) -> None:
        assert version_satisfies(version, spec, "paper") is expected
