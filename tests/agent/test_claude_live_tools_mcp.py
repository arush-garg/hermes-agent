"""Regression: the live MCP bridge must serve tools on mcp 2.x.

mcp 2.x removed ``Server.list_tools`` / ``Server.call_tool``. Registering the
bridge's handlers with those decorators killed every ``provider: claude-cli``
subagent with ``'Server' object has no attribute 'list_tools'``. These tests
drive the real server over Streamable HTTP, so a decorator regression fails
here instead of 35 seconds into a delegated child.
"""

from __future__ import annotations

import asyncio
import socket

import pytest

pytest.importorskip("mcp")
pytest.importorskip("uvicorn")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _result_handlers() -> bool:
    from mcp.server.lowlevel import Server

    return not (hasattr(Server, "list_tools") and hasattr(Server, "call_tool"))


async def _handshake(url: str) -> tuple[list[str], dict, object]:
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with streamable_http_client(url) as streams:
        read, write = streams[0], streams[1]
        async with ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            called = await session.call_tool("web_search", {"q": "hermes"})
    names = [tool.name for tool in listed.tools]
    schema = next(tool.input_schema for tool in listed.tools if tool.name == "web_search")
    return names, schema, called


def test_live_bridge_serves_tools_over_streamable_http(monkeypatch):
    """initialize, tools/list and tools/call round-trip through the real server."""
    import model_tools
    from agent.transports import claude_live_tools_mcp as mod

    seen: dict = {}

    def _catalog(**_kwargs):
        return [{
            "type": "function",
            "function": {
                "name": "web_search",
                "description": "search the web",
                "parameters": {
                    "type": "object",
                    "properties": {"q": {"type": "string"}},
                    "required": ["q"],
                },
            },
        }]

    def _fake_hfc(name, args, **_kwargs):
        seen["name"] = name
        seen["args"] = args
        return {"ok": True, "echo": args.get("q")}

    monkeypatch.setattr(model_tools, "get_tool_definitions", _catalog)
    monkeypatch.setattr(model_tools, "handle_function_call", _fake_hfc)

    bridge = mod.LiveToolsMCPServer(agent=None, port=_free_port())
    bridge.start()
    try:
        names, schema, result = asyncio.run(_handshake(bridge.url))
    finally:
        bridge.stop()

    assert names == ["web_search"]
    assert schema["type"] == "object"
    assert "q" in schema["properties"]
    assert seen == {"name": "web_search", "args": {"q": "hermes"}}
    assert getattr(result, "is_error", False) is False
    text = "".join(getattr(block, "text", "") for block in result.content)
    assert '"echo": "hermes"' in text


def test_decorator_registration_is_what_mcp2_rejects():
    """Pin the failure mode: the removed decorator is an AttributeError."""
    if not _result_handlers():
        pytest.skip("mcp 1.x still provides the decorator this guards against")

    from mcp.server.lowlevel import Server

    with pytest.raises(AttributeError, match="list_tools"):
        Server("hermes-live-tools").list_tools()
