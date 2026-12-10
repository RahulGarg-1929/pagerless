"""The tools served over MCP, through a real MCP client in the same process."""

import asyncio

from mcp.client.client import Client

from pagerless.mcp_server import build_server
from pagerless.tools import TOOL_SPECS, Investigation


def _run(coro):
    return asyncio.run(coro)


def _text(res) -> str:
    return "".join(getattr(c, "text", "") for c in res.content)


async def _list(inv):
    async with Client(build_server(inv)) as client:
        return (await client.list_tools()).tools


def test_lists_every_tool_read_only(snapshot):
    tools = _run(_list(Investigation(snapshot)))
    assert {t.name for t in tools} == {t["name"] for t in TOOL_SPECS}
    for t in tools:
        assert t.description and t.annotations.read_only_hint and not t.annotations.destructive_hint
        assert (getattr(t, "input_schema", None) or t.inputSchema)["type"] == "object"


def test_service_map_can_be_hidden(snapshot):
    tools = _run(_list(Investigation(snapshot, use_service_map=False)))
    assert "service_map" not in {t.name for t in tools}
    assert len(tools) == len(TOOL_SPECS) - 1


def test_calls_return_numbered_results(snapshot):
    inv = Investigation(snapshot)

    async def go():
        async with Client(build_server(inv)) as client:
            a = await client.call_tool("get_alert", {})
            b = await client.call_tool("search_logs", {"query": "deadlock", "service": "ledger"})
            c = await client.call_tool("diff_config", {"service": "ledger"})
            return _text(a), _text(b), _text(c)

    a, b, c = _run(go())
    assert a.startswith("[r1] ") and "PaymentFailureRate" in a
    assert b.startswith("[r2] ") and "deadlock detected" in b
    assert c.startswith("[r3] ")
    assert [r.id for r in inv.results] == ["r1", "r2", "r3"]
