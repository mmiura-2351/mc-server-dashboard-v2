"""The composition root hands every lifecycle use case the one stop-intent count.

A start is held back from a stop only if both use the same ``StopIntentCounter``
(issue #3739). Each use case defaults to a private counter, so a construction
site that forgets the app's one fails silently: its starts and stops pass each
other unseen. ``app.py``'s lifespan closures (the schedule runner's and the
reconciler's use cases) are never built by a test, so this scan checks them, and
every other site, syntactically: each construction must pass ``stop_intents=``
from ``app.state``. ``tests/servers/test_stop_intents.py`` checks the request-
scoped sites at runtime.

The same holds for every ``StartServer``'s ``start_intent_lock=`` (issue #3741):
a start on a private lock can commit its intent between a failed start's check
and its revert, and the revert then undoes it.

And for the in-memory records of a stop's outcome (issues #2478, #3441, #4152):
the composition root's ``StopServer`` s, the late-snapshot sink and the
reconciler share the app's one ``stop_dispatch_refusals``, ``unrecorded_stops``
and ``unannounced_refusals`` (issue #4179). One left on a private default
records what the one that reads the record never sees. The ``StopServer`` s
also share the count of a hold's final snapshots that met a session end
(``final_snapshot_session_ends``, issue #4007): the reconciler builds one per
retry, so on a private one the count never passes one.

And for the record of which Worker holds nothing for a server (issue #4312): a
``StartServer`` on a private one leaves the app's mark in place after its start,
and a release with the Worker gone then records no failed final snapshot for a
Worker that may hold one. A ``StopServer`` or scheduler on a private one only
brings back the false notice the record exists to drop.

The scan matches bare-name calls only (``StartServer(...)``). A qualified call
(``lifecycle.StartServer(...)``), an ``import ... as`` alias, a subclass or a
``functools.partial`` escapes it, and nothing checks the lifespan sites at
runtime behind it. ``src`` has no such construction today; keep it that way.
"""

from __future__ import annotations

import ast
from collections.abc import Collection
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "src" / "mc_server_dashboard_api"

# The use cases that bump or read the count.
_USERS = {"StartServer", "StopServer", "StopServersAssignedToWorker"}

# The late-snapshot sink's StopServer runs only the late release, which neither
# bumps nor reads the count, so it keeps its private default.
_PRIVATE_BY_DESIGN = {Path("servers/adapters/late_snapshot_result_sink.py")}


# Each holder of a stop's records, with the records it takes: keyword, and the
# app.state attribute that holds the app's one instance.
_RECORD_HOLDERS: dict[str, dict[str, str]] = {
    "StopServer": {
        "stop_refusals": "stop_dispatch_refusals",
        "unrecorded_stops": "unrecorded_stops",
        "unannounced_refusals": "unannounced_refusals",
        "final_snapshot_session_ends": "final_snapshot_session_ends",
    },
    "ServersLateSnapshotResultSink": {
        "unrecorded_stops": "unrecorded_stops",
        "unannounced_refusals": "unannounced_refusals",
    },
    "RunReconcilerTick": {
        "stop_refusals": "stop_dispatch_refusals",
        "unrecorded_stops": "unrecorded_stops",
    },
}


def _constructions(
    path: Path, names: Collection[str] = _USERS
) -> list[tuple[str, ast.Call]]:
    """Each bare-name construction of one of ``names``, with its name."""

    return [
        (node.func.id, node)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in names
    ]


def _passes_app_state(call: ast.Call, name: str, attr: str | None = None) -> bool:
    # ``name=app.state.<attr>`` or ``name=request.app.state.<attr>``; ``attr`` is
    # ``name`` unless given.
    value = next((kw.value for kw in call.keywords if kw.arg == name), None)
    return (
        isinstance(value, ast.Attribute)
        and value.attr == (attr or name)
        and isinstance(value.value, ast.Attribute)
        and value.value.attr == "state"
    )


def test_every_lifecycle_use_case_gets_the_app_stop_intent_count() -> None:
    offenders = [
        f"{path.relative_to(_SRC)}:{call.lineno}: {name}(...)"
        for path in sorted(_SRC.rglob("*.py"))
        if path.relative_to(_SRC) not in _PRIVATE_BY_DESIGN
        for name, call in _constructions(path)
        if not _passes_app_state(call, "stop_intents")
    ]
    assert not offenders, (
        "Pass the app's one counter, stop_intents=app.state.stop_intents (or "
        "request.app.state.stop_intents), so these starts and stops see each "
        "other:\n" + "\n".join(offenders)
    )


def test_every_start_gets_the_app_start_intent_lock() -> None:
    offenders = [
        f"{path.relative_to(_SRC)}:{call.lineno}: {name}(...)"
        for path in sorted(_SRC.rglob("*.py"))
        for name, call in _constructions(path)
        if name == "StartServer" and not _passes_app_state(call, "start_intent_lock")
    ]
    assert not offenders, (
        "Pass the app's one lock, start_intent_lock=app.state.start_intent_lock "
        "(or request.app.state.start_intent_lock), so a failed start's revert "
        "cannot undo another start's intent:\n" + "\n".join(offenders)
    )


# The holders of the app's one ``nothing_held`` record (issue #4312). The
# late-snapshot sink's StopServer never reaches the release that reads it.
_NOTHING_HELD_HOLDERS = {"StartServer", "StopServer", "RunSnapshotCadenceTick"}


def test_every_holder_of_the_nothing_held_record_gets_the_apps() -> None:
    found = [
        (path, name, call)
        for path in sorted(_SRC.rglob("*.py"))
        if path.relative_to(_SRC) not in _PRIVATE_BY_DESIGN
        for name, call in _constructions(path, _NOTHING_HELD_HOLDERS)
    ]
    offenders = [
        f"{path.relative_to(_SRC)}:{call.lineno}: {name}(...)"
        for path, name, call in found
        if not _passes_app_state(call, "nothing_held")
    ]
    assert not offenders, (
        "Pass the app's one record, nothing_held=app.state.nothing_held (or "
        "request.app.state.nothing_held), so a start forgets the mark a release "
        "reads:\n" + "\n".join(offenders)
    )
    # Not vacuous: every holder is found.
    assert {name for _, name, _ in found} == _NOTHING_HELD_HOLDERS


def test_every_holder_of_a_stops_records_gets_the_apps() -> None:
    root = (_SRC / "app.py", _SRC / "dependencies.py")
    found = [
        (path, name, call)
        for path in root
        for name, call in _constructions(path, _RECORD_HOLDERS)
    ]
    offenders = [
        f"{path.relative_to(_SRC)}:{call.lineno}: {name}({keyword}=...)"
        for path, name, call in found
        for keyword, attr in _RECORD_HOLDERS[name].items()
        if not _passes_app_state(call, keyword, attr)
    ]
    assert not offenders, (
        "Pass the app's one record, as <keyword>=app.state.<record> (or "
        "request.app.state.<record>), so what a stop records is what the "
        "reconciler and the late-snapshot sink read:\n" + "\n".join(offenders)
    )
    # Not vacuous: each holder is found, and the schedule runner's, the
    # reconciler's and the HTTP StopServer at least. A new site only raises the
    # count.
    names = [name for _, name, _ in found]
    assert set(names) == set(_RECORD_HOLDERS)
    assert names.count("StopServer") >= 3


def test_the_scan_sees_the_constructions_it_guards() -> None:
    """Not vacuous: the composition root's sites, and the exempt one, are found."""

    found = {
        name
        for path in (_SRC / "app.py", _SRC / "dependencies.py")
        for name, _ in _constructions(path)
    }
    assert found == _USERS
    # The schedule runner's and the reconciler's StartServer and StopServer. A
    # new lifespan site only raises the count; fewer means the scan lost sight
    # of one (a renamed or qualified call, see the module docstring).
    lifespan_sites = len(_constructions(_SRC / "app.py"))
    assert lifespan_sites >= 4, (
        f"the scan sees {lifespan_sites} lifespan constructions in app.py, "
        "expected at least the 4 it was written against; if one moved behind "
        "a qualified name or an alias, make it a bare-name call again"
    )
    for exempt in _PRIVATE_BY_DESIGN:
        assert _constructions(_SRC / exempt), f"{exempt} no longer builds one"
