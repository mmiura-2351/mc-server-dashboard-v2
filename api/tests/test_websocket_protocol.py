"""Guard that uvicorn has a usable WebSocket protocol implementation.

Bare ``uvicorn`` ships no WS protocol library, so without the ``websockets`` runtime
dependency its auto-selector would resolve ``AutoWebSocketsProtocol`` to ``None`` and
silently downgrade every WS upgrade to a plain HTTP GET. The TestClient-based WS tests
do not catch this: Starlette's TestClient speaks WS in-process without uvicorn's
protocol layer.
"""

from uvicorn.protocols.websockets.auto import AutoWebSocketsProtocol


def test_uvicorn_websocket_protocol_is_available() -> None:

    assert AutoWebSocketsProtocol is not None
