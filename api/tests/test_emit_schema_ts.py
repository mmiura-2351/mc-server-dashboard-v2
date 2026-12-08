"""Tests for the emitter that writes the Web UI's ``schema.ts`` (issue #4090)."""

import json
from pathlib import Path

import pytest

from mc_server_dashboard_api.emit_schema_ts import emit, main

_WEBUI = Path(__file__).resolve().parents[2] / "webui"


def test_emit_reproduces_the_committed_schema_ts() -> None:
    document = json.loads((_WEBUI / "openapi.json").read_text(encoding="utf-8"))

    emitted = emit(document)

    assert emitted == (_WEBUI / "src/api/schema.ts").read_text(encoding="utf-8")


def test_unknown_construct_stops_generation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    document = {
        "openapi": "3.1.0",
        "info": {"title": "t", "version": "1"},
        "paths": {},
        "components": {"schemas": {"Kind": {"const": "server"}}},
    }
    source = tmp_path / "openapi.json"
    source.write_text(json.dumps(document), encoding="utf-8")
    out = tmp_path / "schema.ts"

    assert main([str(source), str(out)]) == 1

    assert not out.exists()
    assert "#/components/schemas/Kind: key(s) ['const']" in capsys.readouterr().err


def test_comment_end_in_a_description_is_escaped() -> None:
    cron = {"type": "string", "description": "Cron line, for example */15 * * * *."}
    document = {
        "openapi": "3.1.0",
        "info": {"title": "t", "version": "1"},
        "paths": {},
        "components": {
            "schemas": {"Schedule": {"type": "object", "properties": {"cron": cron}}}
        },
    }

    emitted = emit(document)

    assert "/** @description Cron line, for example *\\/15 * * * *. */\n" in emitted
    assert "*/15" not in emitted
