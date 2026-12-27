"""MCP Streamable HTTP transport (stateless, JSON responses).

One endpoint, ``POST /mcp``: a JSON-RPC message in, a JSON-RPC message out. No
sessions and no server-initiated stream, so GET and DELETE answer 405, as the
spec allows.

Like SSE, it only listens on localhost. To reach it from outside, put a TLS
reverse proxy in front (docs/server/cloud.md).
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import sys
from typing import Any

from aiohttp import web

from serverlens.auth.token_auth import TokenAuth
from serverlens.transport.base import MessageHandler, TransportInterface

MAX_BODY_BYTES = 1024 * 1024
# Unknown tokens waiting for argon2 (about 0.1 s each).
MAX_AUTH_QUEUE = 10


class HttpTransport(TransportInterface):
    def __init__(self, host: str, port: int, auth: TokenAuth) -> None:
        self._host = host
        self._port = port
        self._auth = auth
        self._handler: MessageHandler | None = None
        # Modules are synchronous and were written for one caller at a time.
        self._call_lock = asyncio.Lock()
        self._auth_lock = asyncio.Lock()
        self._auth_queue = 0

    def on_message(self, handler: MessageHandler) -> None:
        self._handler = handler

    def start(self) -> None:
        asyncio.run(self._run())

    def create_app(self) -> web.Application:
        app = web.Application(client_max_size=MAX_BODY_BYTES)
        app.router.add_post("/mcp", self._handle_post)
        app.router.add_get("/mcp", self._method_not_allowed)
        app.router.add_delete("/mcp", self._method_not_allowed)
        return app

    async def _run(self) -> None:
        runner = web.AppRunner(self.create_app(), access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self._host, self._port)
        await site.start()

        print(
            f"[ServerLens] HTTP transport listening on {self._host}:{self._port}/mcp",
            file=sys.stderr,
        )

        try:
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()

    async def _handle_post(self, request: web.Request) -> web.Response:
        client_ip = _client_ip(request)

        auth_header = request.headers.get("Authorization", "")

        # A known token skips the queue, so strangers' wrong tokens cannot hold it up.
        allowed = self._auth.is_verified(auth_header, client_ip)
        if not allowed:
            if self._auth_queue >= MAX_AUTH_QUEUE:
                return web.json_response(
                    {"error": "Too many authorization attempts"},
                    status=503,
                    headers={"Retry-After": "1"},
                )
            # argon2 is deliberately slow and memory-hungry: off the event loop, one at a time.
            self._auth_queue += 1
            try:
                async with self._auth_lock:
                    allowed = await asyncio.to_thread(self._auth.verify, auth_header, client_ip)
            finally:
                self._auth_queue -= 1
        if not allowed:
            return web.json_response(
                {"error": "Unauthorized"},
                status=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

        try:
            message: Any = json.loads(await request.text())
        except ValueError:
            return _rpc_error(-32700, "Parse error")
        if not isinstance(message, dict):
            return _rpc_error(-32600, "Invalid Request")

        assert self._handler is not None
        async with self._call_lock:
            response = await asyncio.to_thread(self._handler, message, client_ip)

        if response is None:
            return web.Response(status=202)
        return web.json_response(
            response, dumps=lambda data: json.dumps(data, ensure_ascii=False),
        )

    async def _method_not_allowed(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {"error": "Method Not Allowed. Use POST."},
            status=405,
            headers={"Allow": "POST"},
        )


def _rpc_error(code: int, message: str) -> web.Response:
    return web.json_response(
        {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}},
        status=400,
    )


def _client_ip(request: web.Request) -> str:
    """Address of the caller. The peer is the local reverse proxy, so take X-Real-IP from it."""
    peername = request.transport.get_extra_info("peername") if request.transport else None
    peer = peername[0] if peername else "127.0.0.1"
    try:
        if ipaddress.ip_address(peer).is_loopback:
            return str(ipaddress.ip_address(request.headers.get("X-Real-IP", "").strip()))
    except ValueError:
        pass
    return peer
