"""Streamable HTTP transport guarded by a Bearer token, Host and Origin checks.

* Bearer: every request must carry ``Authorization: Bearer <TG_MCP_HTTP_TOKEN>``
  (constant-time comparison). The server refuses to start without a token.
* Host / Origin: the MCP SDK's DNS-rebinding protection, configured here with
  the loopback names for the bound port plus ``http.allowed_origins``.
"""

from __future__ import annotations

import hmac
import json
import socket

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import Config, ConfigError

MIN_TOKEN_LEN = 24


def listen_socket(host: str, port: int) -> socket.socket:
    """Bind and listen before anything else starts, so a busy port fails fast and clearly."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        return socket.create_server((host, port), family=family)
    except OSError as exc:
        raise ConfigError(
            f"cannot listen on {host}:{port}: {exc.strerror or exc}. Another program may be using the port; "
            "pick another with --port or [http] port in config.toml"
        ) from None


class BearerAuth:
    def __init__(self, app: ASGIApp, token: str):
        self.app = app
        self._token = token.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        header = b""
        for name, value in scope.get("headers", []):
            if name == b"authorization":
                header = value
                break
        scheme, _, presented = header.partition(b" ")
        if scheme.lower() != b"bearer" or not hmac.compare_digest(presented.strip(), self._token):
            body = json.dumps({"error": "unauthorized"}).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"www-authenticate", b'Bearer realm="tg-mcp"'),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def security_settings(cfg: Config) -> TransportSecuritySettings:
    port = cfg.http_port
    hosts = {cfg.http_host, "127.0.0.1", "localhost", "[::1]"}
    allowed_hosts = sorted({h for host in hosts for h in (host, f"{host}:{port}")})
    origins = sorted({f"http://{h}:{port}" for h in hosts} | set(cfg.allowed_origins))
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=allowed_hosts, allowed_origins=origins
    )


def build_http_app(server: MCPServer, cfg: Config) -> ASGIApp:
    token = cfg.http_token
    if not token or len(token) < MIN_TOKEN_LEN:
        raise ConfigError(
            f"HTTP transport needs TG_MCP_HTTP_TOKEN of at least {MIN_TOKEN_LEN} characters; "
            "create one with `tg-mcp token`"
        )
    inner = server.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=security_settings(cfg),
        host=cfg.http_host,
    )
    return BearerAuth(inner, token)
