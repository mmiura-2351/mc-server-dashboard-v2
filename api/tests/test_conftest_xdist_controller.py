"""Unit tests for the xdist-controller guard on scratch-DB creation.

Under ``pytest -n``, ``pytest_configure`` runs once on the xdist *controller* and once
per *worker*. Only workers run tests, so
:func:`tests.conftest._is_xdist_controller` lets it skip the scratch database on the
controller while still creating it for workers and for serial (no ``-n``) runs.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import pytest

from tests.conftest import _is_xdist_controller


def _config(*, dist: str | None = "no", worker: bool = False) -> pytest.Config:
    """A minimal stand-in for ``pytest.Config``.

    Has the two attributes the predicate reads: ``config.option.dist`` (present only
    when xdist registered its options) and ``config.workerinput`` (present only on an
    xdist worker).
    """
    option = SimpleNamespace() if dist is None else SimpleNamespace(dist=dist)
    config = SimpleNamespace(option=option)
    if worker:
        config.workerinput = {"workerid": "gw0"}
    return cast(pytest.Config, config)


@pytest.mark.parametrize(
    ("dist", "worker", "expected"),
    [
        pytest.param("load", False, True, id="xdist-controller"),
        pytest.param("load", True, False, id="xdist-worker"),
        pytest.param("no", False, False, id="serial-run"),
        # Without the options, create the DB rather than risk a run on a shared one.
        pytest.param(None, False, False, id="missing-xdist-options"),
    ],
)
def test_xdist_controller_detection(
    dist: str | None, worker: bool, expected: bool
) -> None:
    assert _is_xdist_controller(_config(dist=dist, worker=worker)) is expected
