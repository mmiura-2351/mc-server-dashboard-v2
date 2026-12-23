"""Read one code or message out of the shared command-error contract table.

``proto/contract/command_error_contract.json`` declares which ``CommandErrorCode`` the
Worker emits per (command kind, precondition), and
``tests/servers/test_command_error_contract.py`` pins the API's match sites to it.
This helper lets a *behavioural* test drive its fake control plane with the code the
Worker really answers for a precondition. A test that hardcodes the status passes
whatever the contract says; one that reads the row follows the contract, so the
behaviour under test must still hold when the row changes.

:func:`worker_message` does the same for the refusals the API tells apart by text:
``is_working_set_absent_refusal`` keys on a phrase inside the Worker's message. The
Worker's own test asserts what it emits against the table.
"""

from __future__ import annotations

import json
from pathlib import Path

from mc_server_dashboard_api.servers.domain.control_plane import CommandStatus

# Repo root: tests/servers/<file> -> api/ -> repo root.
_CONTRACT_PATH = (
    Path(__file__).resolve().parents[3]
    / "proto"
    / "contract"
    / "command_error_contract.json"
)


def worker_status(kind: str, precondition: str) -> CommandStatus:
    """The ``CommandStatus`` the Worker emits for ``kind`` in ``precondition``."""

    rows = json.loads(_CONTRACT_PATH.read_text())["rows"]
    for row in rows:
        if row["kind"] == kind and row["precondition"] == precondition:
            return CommandStatus(row["code"])
    raise AssertionError(
        f"the contract table has no row for ({kind}, {precondition}); "
        "add it there rather than hardcoding a status here"
    )


def worker_message(name: str) -> str:
    """The refusal text the Worker emits, as the table's ``messages`` declares it.

    A ``%s`` in it stands for a runtime value (the working dir), left for the
    caller to fill in; the Worker test pins the text around it.
    """

    messages = json.loads(_CONTRACT_PATH.read_text())["messages"]
    for message in messages:
        if message["name"] == name:
            text: str = message["text"]
            return text
    raise AssertionError(
        f"the contract table declares no message named {name!r}; declare it there, "
        "on the rows whose cells emit it, rather than hand-copying the Worker literal"
    )
