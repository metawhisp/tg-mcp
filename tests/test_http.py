from __future__ import annotations

from dataclasses import replace

import pytest
from mcp.server.mcpserver import MCPServer
from starlette.testclient import TestClient

from tg_mcp.config import ConfigError, load_config
from tg_mcp.http import build_http_app

TOKEN = "t" * 40
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
}
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def make_client(tmp_path, **settings):
    cfg = replace(load_config(tmp_path), http_token=TOKEN, http_port=8765, **settings)
    server = MCPServer(name="t")

    @server.tool()
    def ping() -> str:
        return "pong"

    return TestClient(build_http_app(server, cfg), base_url="http://127.0.0.1:8765")


def test_refuses_to_start_without_a_strong_token(tmp_path):
    cfg = replace(load_config(tmp_path), http_token="short")
    with pytest.raises(ConfigError):
        build_http_app(MCPServer(name="t"), cfg)


def test_requires_bearer_token(tmp_path):
    with make_client(tmp_path) as client:
        assert client.post("/mcp", json=INIT, headers=HEADERS).status_code == 401
        bad = client.post("/mcp", json=INIT, headers={**HEADERS, "authorization": "Bearer " + "x" * 40})
        assert bad.status_code == 401 and bad.headers["www-authenticate"].startswith("Bearer")
        ok = client.post("/mcp", json=INIT, headers={**HEADERS, "authorization": f"Bearer {TOKEN}"})
        assert ok.status_code == 200


def test_rejects_foreign_host_and_origin_even_with_token(tmp_path):
    auth = {**HEADERS, "authorization": f"Bearer {TOKEN}"}
    with make_client(tmp_path) as client:
        evil_host = client.post("/mcp", json=INIT, headers={**auth, "host": "evil.example:8765"})
        assert evil_host.status_code in (400, 403, 421)
        evil_origin = client.post("/mcp", json=INIT, headers={**auth, "origin": "https://evil.example"})
        assert evil_origin.status_code in (400, 403)
        local_origin = client.post("/mcp", json=INIT, headers={**auth, "origin": "http://localhost:8765"})
        assert local_origin.status_code == 200


def test_busy_port_fails_fast_with_a_clear_error():
    import socket

    from tg_mcp.http import listen_socket

    taken = socket.create_server(("127.0.0.1", 0))
    port = taken.getsockname()[1]
    try:
        with pytest.raises(ConfigError, match=f"cannot listen on 127.0.0.1:{port}"):
            listen_socket("127.0.0.1", port)
    finally:
        taken.close()


def test_free_port_is_bound_and_listening():
    import socket

    from tg_mcp.http import listen_socket

    sock = listen_socket("127.0.0.1", 0)
    try:
        port = sock.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass
    finally:
        sock.close()


async def test_only_authorized_http_reaches_the_server():
    from tg_mcp.http import BearerAuth

    reached, sent = [], []

    async def inner(scope, receive, send):
        reached.append(scope["type"])

    async def send(message):
        sent.append(message)

    guard = BearerAuth(inner, TOKEN)
    await guard({"type": "lifespan"}, None, send)
    await guard({"type": "websocket", "headers": []}, None, send)
    assert reached == ["lifespan"] and sent == [{"type": "websocket.close", "code": 1008}]


def test_an_address_other_computers_use_is_accepted_as_host(tmp_path):
    from tg_mcp.http import security_settings

    cfg = replace(load_config(tmp_path), http_host="fd00::5", allow_remote=True)
    assert "[fd00::5]:8765" in security_settings(cfg).allowed_hosts


def test_a_page_from_an_allowed_origin_can_call_and_others_cannot(tmp_path):
    ask = {"access-control-request-method": "POST", "access-control-request-headers": "authorization,content-type"}
    with make_client(tmp_path, allowed_origins=("https://ok.example",)) as client:
        allowed = client.options("/mcp", headers={**ask, "origin": "https://ok.example"})
        assert allowed.status_code == 200
        assert allowed.headers["access-control-allow-origin"] == "https://ok.example"
        foreign = client.options("/mcp", headers={**ask, "origin": "https://evil.example"})
        assert foreign.status_code == 400 and "access-control-allow-origin" not in foreign.headers
        origin = {**HEADERS, "origin": "https://ok.example"}
        assert client.post("/mcp", json=INIT, headers=origin).status_code == 401
        answer = client.post("/mcp", json=INIT, headers={**origin, "authorization": f"Bearer {TOKEN}"})
        assert answer.status_code == 200 and answer.headers["access-control-allow-origin"] == "https://ok.example"
    with make_client(tmp_path) as client:  # nothing allowed: no answer to any page
        assert client.options("/mcp", headers={**ask, "origin": "https://ok.example"}).status_code == 401
