"""The migrate and api services reach the database whatever its names hold.

``compose.yaml`` cannot percent-encode a value, so it passes ``POSTGRES_USER``,
``POSTGRES_PASSWORD`` and ``POSTGRES_DB`` apart from ``database.url``, and the API puts
them into the URL (CONFIGURATION.md Section 5.2).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import make_url

from mc_server_dashboard_api.config import load_settings

_COMPOSE_FILE = Path(__file__).resolve().parents[2] / "compose.yaml"


@pytest.mark.parametrize("service", ["migrate", "api"])
def test_a_database_name_or_user_may_hold_any_character(
    monkeypatch: pytest.MonkeyPatch, service: str
) -> None:
    values = {
        "POSTGRES_USER": "us@er:/?#%41",
        "POSTGRES_PASSWORD": "P@ss%41w0rd",
        "POSTGRES_DB": "my@db:/?#%41",
    }
    compose = _COMPOSE_FILE.read_text()
    block = re.split(r"\n  \w[\w-]*:\n", compose.split(f"\n  {service}:\n")[1])[0]
    monkeypatch.delenv("MCD_API_DATABASE__URL")
    for name, value in re.findall(r"\n      (MCD_API_DATABASE__\w+): (.*)", block):
        for variable, typed in values.items():
            value = value.replace(f"${{{variable}}}", typed)
        monkeypatch.setenv(name, value.strip('"'))

    url = make_url(load_settings(config_file=None).database.url)

    assert (url.username, url.password, url.database) == tuple(values.values())
    assert (url.host, url.port) == ("db", 5432)
