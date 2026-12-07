"""The per-test timeout also bounds the teardown of a failed test (issue #4409).

pytest-timeout cancels its timer when a phase fails, so the fixture teardown
that followed had no limit, and a teardown that blocked hung the gate. The
conftest re-arms the timer for that teardown.

The test runs an inner pytest session that loads the conftest, with the
timeout options passed explicitly, so the outer session's own timer and
``addopts`` do not affect the outcome.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests import conftest

pytest_plugins = ["pytester"]


def test_a_blocked_teardown_after_a_failed_test_is_cut_at_the_timeout(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The inner session must not create a scratch database of its own.
    monkeypatch.delenv("MCD_TEST_DATABASE_URL", raising=False)
    monkeypatch.delenv("MCD_TEST_DATABASE_URL_BASE", raising=False)
    monkeypatch.setenv("PYTHONPATH", str(Path(conftest.__file__).parents[1]))
    pytester.makepyfile(
        """
        import time

        import pytest

        @pytest.fixture
        def blocks_in_teardown():
            yield
            time.sleep(30)

        def test_fails(blocks_in_teardown):
            assert False
        """
    )

    result = pytester.run(
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "tests.conftest",
        "-p",
        "no:cacheprovider",
        "--timeout=5",
        "--timeout-method=signal",
        timeout=60,
    )

    result.assert_outcomes(failed=1, errors=1)
    result.stdout.fnmatch_lines(["*Timeout (>5.0s) from pytest-timeout*"])
