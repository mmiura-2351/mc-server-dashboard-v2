"""The API server entry point: bind the HTTP listener from configuration.

``server.host`` and ``server.http_port`` (CONFIGURATION.md Section 5.1) are
authoritative, so the image's entry command carries no bind
arguments at all and this module supplies them from the same loader
``create_app`` uses. ``server.host`` governs the control-plane gRPC bind too
(``app.py``).

Run as ``python -m mc_server_dashboard_api.serve`` (the image's ``CMD``).
"""

from __future__ import annotations

import sys

import uvicorn

from mc_server_dashboard_api.app import _resolve_config_file, create_app
from mc_server_dashboard_api.config import describe_settings_error, load_settings


def main() -> None:
    try:
        settings = load_settings(_resolve_config_file())
    except (ValueError, OSError) as exc:
        # One line naming the key and the rule, as the operator commands write it.
        # pydantic's own message echoes a failed section check's
        # input, the section's secrets included.
        sys.exit(f"invalid configuration: {describe_settings_error(exc)}")
    # Passed as a *factory*, not as a built app: uvicorn configures logging in
    # ``Config.__init__`` and calls the factory later (``Config.load``), so
    # ``create_app``'s own ``configure_logging`` runs last. Building the app here
    # and handing over the instance would let uvicorn's ``dictConfig`` land on
    # top of the configured handler instead.
    #
    # Everything except host/port and proxy_headers stays at uvicorn's defaults,
    # notably ``ws="auto"``, which lets the installed ``websockets`` back the
    # ``/events`` sockets.
    #
    # ``proxy_headers=False``: uvicorn's default replaces a loopback peer's
    # address with its ``X-Forwarded-For`` hop (``FORWARDED_ALLOW_IPS``) before
    # the app sees it, a trust list ``auth.proxy.*`` neither names nor controls.
    # Off, the app gets the real peer and ``auth.proxy.*`` is the only trust list
    # (SECURITY.md Section 4).
    uvicorn.run(
        lambda: create_app(settings),
        factory=True,
        host=settings.server.host,
        port=settings.server.http_port,
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
