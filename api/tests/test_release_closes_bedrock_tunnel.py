"""Every release of a server's assignment closes its Bedrock tunnel.

A server's Bedrock tunnel token is valid until the server stops (RELAY.md Section 11).
The token lives in the API's memory and the tunnel on the Worker, outside the
transaction that releases the row, so each release closes them itself once it lands,
with ``BedrockTunnelSync.sync_observed(..., running=False)``. A release that forgets
leaves the former token valid, and nothing else fails. This scan checks syntactically
that every function calling a release method of the server repository makes that call
too.

A release method is ``clear_assignment_after_final_snapshot``,
``clear_stale_assignment``, or ``record_observed_state`` with an ``unassign`` that is
not ``False``, called on ``….servers``. The scan matches attribute calls only.
"""

from __future__ import annotations

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "src" / "mc_server_dashboard_api"

_RELEASES = {"clear_assignment_after_final_snapshot", "clear_stale_assignment"}


def _is_release(call: ast.Call) -> bool:
    func = call.func
    if not (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "servers"
    ):
        return False
    if func.attr in _RELEASES:
        return True
    unassign = next((kw.value for kw in call.keywords if kw.arg == "unassign"), None)
    return (
        func.attr == "record_observed_state"
        and unassign is not None
        and not (isinstance(unassign, ast.Constant) and unassign.value is False)
    )


def _closes_the_tunnel(call: ast.Call) -> bool:
    running = next((kw.value for kw in call.keywords if kw.arg == "running"), None)
    return (
        isinstance(call.func, ast.Attribute)
        and call.func.attr == "sync_observed"
        and isinstance(running, ast.Constant)
        and running.value is False
    )


def _releasing_functions() -> list[tuple[str, bool]]:
    """Each function that calls a release method, and whether it closes the tunnel."""

    found: list[tuple[str, bool]] = []
    for path in sorted(_SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            calls = [n for n in ast.walk(node) if isinstance(n, ast.Call)]
            if any(_is_release(call) for call in calls):
                found.append(
                    (
                        f"{path.relative_to(_SRC)}:{node.lineno}: {node.name}",
                        any(_closes_the_tunnel(call) for call in calls),
                    )
                )
    return found


def test_every_release_closes_the_bedrock_tunnel() -> None:
    found = _releasing_functions()
    offenders = [where for where, closes in found if not closes]
    assert not offenders, (
        "Close the Bedrock tunnel once the release lands, with "
        "bedrock_tunnel_sync.sync_observed(..., running=False), so the released "
        "server's token stops validating:\n" + "\n".join(offenders)
    )
    # Not vacuous: the stop's release after its final snapshot, its late release,
    # its stale-assignment release and the release without the snapshot. A new
    # release only raises the count.
    assert len(found) >= 4
