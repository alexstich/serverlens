from __future__ import annotations

import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

from serverlens.application import Application
from serverlens.auth.token_auth import TokenAuth
from serverlens.config import Config
from serverlens.mcp.server import Server
from serverlens.module.system_info import SystemInfo
from serverlens.transport.http import HttpTransport

TOKEN = TokenAuth.generate_token()
TOKEN_HASH = TokenAuth.hash_token(TOKEN)
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def make_client(max_failed=5, expires="2999-01-01", seen=None):
    config = Config({
        "auth": {"tokens": [{"hash": TOKEN_HASH, "expires": expires}], "max_failed_attempts": max_failed},
        "system": {"enabled": True},
    })
    server = Server()
    server.register_module(SystemInfo(config))
    transport = HttpTransport("127.0.0.1", 0, TokenAuth(config))

    def handler(message, client_ip):
        if seen is not None:
            seen.append(client_ip)
        return server.handle_message(message, client_ip)

    transport.on_message(handler)
    return TestClient(TestServer(transport.create_app()))


def rpc(method, **params):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


async def test_initialize_and_list_tools():
    async with make_client() as client:
        r = await client.post("/mcp", json=rpc("initialize", protocolVersion="2025-06-18"), headers=AUTH)
        assert r.status == 200 and r.content_type == "application/json"
        assert (await r.json())["result"]["protocolVersion"] == "2025-06-18"

        r = await client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=AUTH)
        assert r.status == 202 and await r.text() == ""

        tools = (await (await client.post("/mcp", json=rpc("tools/list"), headers=AUTH)).json())["result"]["tools"]
        assert "system_overview" in {t["name"] for t in tools}
        assert all(t["annotations"]["readOnlyHint"] for t in tools)


# 2025-03-26 requires batches, which we do not accept.
@pytest.mark.parametrize("version", ["2099-01-01", "2025-03-26"])
async def test_unsupported_protocol_version_gets_our_latest(version):
    async with make_client() as client:
        r = await client.post("/mcp", json=rpc("initialize", protocolVersion=version), headers=AUTH)
        assert (await r.json())["result"]["protocolVersion"] == "2025-06-18"


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}])
async def test_bad_token_is_rejected(headers):
    seen = []
    async with make_client(seen=seen) as client:
        r = await client.post("/mcp", json=rpc("tools/list"), headers=headers)
        assert r.status == 401
        assert seen == []


async def test_expired_token_is_rejected():
    async with make_client(expires="2000-01-01") as client:
        assert (await client.post("/mcp", json=rpc("ping"), headers=AUTH)).status == 401


@pytest.mark.parametrize("max_failed,status", [(2, 401), (0, 200)])
async def test_lockout_can_be_disabled(max_failed, status):
    async with make_client(max_failed=max_failed) as client:
        for _ in range(3):
            await client.post("/mcp", json=rpc("ping"), headers={"Authorization": "Bearer wrong"})
        assert (await client.post("/mcp", json=rpc("ping"), headers=AUTH)).status == status


async def test_malformed_body_and_methods():
    async with make_client() as client:
        assert (await client.post("/mcp", data="{", headers=AUTH)).status == 400
        assert (await client.post("/mcp", json=[rpc("ping")], headers=AUTH)).status == 400
        assert (await client.get("/mcp")).status == 405
        assert (await client.delete("/mcp")).status == 405


async def test_client_ip_comes_from_the_local_proxy():
    seen = []
    async with make_client(seen=seen) as client:
        await client.post("/mcp", json=rpc("ping"), headers={**AUTH, "X-Real-IP": "203.0.113.7"})
        await client.post("/mcp", json=rpc("ping"), headers={**AUTH, "X-Real-IP": "junk"})
    assert seen == ["203.0.113.7", "127.0.0.1"]


def test_http_transport_requires_a_token():
    config = Config({"server": {"transport": "http"}})
    with pytest.raises(RuntimeError, match="auth.tokens"):
        config._validate()


@pytest.mark.parametrize("method,params,ok", [
    ("initialize", None, True),
    ("initialize", [], False),
    ("tools/call", None, False),
    ("tools/call", {"name": "system_overview", "arguments": None}, True),
    ("tools/call", {"name": "system_overview", "arguments": [1]}, False),
])
async def test_odd_params(method, params, ok):
    async with make_client() as client:
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        r = await client.post("/mcp", json=body, headers=AUTH)
        answer = await r.json()
        assert r.status == 200
        assert "result" in answer if ok else answer["error"]["code"] == -32602


async def test_known_token_skips_a_flood_of_wrong_ones():
    async with make_client(max_failed=0) as client:
        assert (await client.post("/mcp", json=rpc("ping"), headers=AUTH)).status == 200
        flood = [
            asyncio.create_task(client.post("/mcp", json=rpc("ping"), headers={"Authorization": f"Bearer sl_{i}"}))
            for i in range(30)
        ]
        await asyncio.sleep(0.05)
        assert (await client.post("/mcp", json=rpc("ping"), headers=AUTH)).status == 200
        assert not all(t.done() for t in flood)
        assert {r.status for r in await asyncio.gather(*flood)} == {401, 503}


def test_verified_token_still_expires_and_respects_lockout(monkeypatch):
    entry = {"hash": TOKEN_HASH, "expires": "2999-01-01"}
    auth = TokenAuth(Config({"auth": {"tokens": [entry], "max_failed_attempts": 1}}))
    header = AUTH["Authorization"]
    assert not auth.is_verified(header) and auth.verify(header) and auth.is_verified(header)
    assert not auth.is_verified(TOKEN)
    assert not auth.verify("Bearer wrong", "10.0.0.1") and not auth.verify(header, "10.0.0.1")
    entry["expires"] = "2000-01-01"
    assert not auth.is_verified(header) and not auth.verify(header)


def test_lockout_setting_is_checked(tmp_path, capsys):
    config = Config({"server": {"transport": "stdio"}, "auth": {"max_failed_attempts": -5}})
    with pytest.raises(RuntimeError, match="max_failed_attempts"):
        config._validate()

    path = tmp_path / "config.yaml"
    path.write_text(
        "server: {transport: http}\naudit: {enabled: false}\n"
        "auth: {max_failed_attempts: 0, tokens: [{hash: x}]}\n"
    )
    Application(str(path))
    assert "lockout after failed attempts is off" in capsys.readouterr().err
