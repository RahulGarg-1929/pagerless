"""The investigation tools as an MCP server.

The agent connects to this server in-process for evals. You can also serve it
over stdio to any MCP client (Claude Desktop, an IDE, your own agent):

    PAGERLESS_INCIDENT=inc-004-deadlock pagerless mcp

Every tool is read-only. Each result starts with its id, like "[r3]", which is
what an answer must cite as evidence.
"""

from __future__ import annotations

import os

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from .tools import TOOL_SPECS, Investigation

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
DESCRIPTIONS = {t["name"]: t["description"] for t in TOOL_SPECS}


def build_server(inv: Investigation) -> MCPServer:
    server = MCPServer("pagerless-investigation", instructions="Read-only tools over one incident's logs, traces, metrics, deploys and container events.")

    def run(tool: str, **args) -> str:
        r = inv.call(tool, args)
        return f"[{r.id}] {r.text}"

    def add(fn):
        name = fn.__name__
        if name == "service_map" and not inv.use_service_map:
            return
        server.tool(name=name, description=DESCRIPTIONS[name], annotations=READ_ONLY, structured_output=False)(fn)

    def get_alert() -> str:
        return run("get_alert")

    def service_map() -> str:
        return run("service_map")

    def list_metrics() -> str:
        return run("list_metrics")

    def query_metric(name: str, filter: str = "") -> str:
        return run("query_metric", name=name, filter=filter)

    def error_summary() -> str:
        return run("error_summary")

    def search_logs(query: str = "", service: str = "", level: str = "", limit: int = 25) -> str:
        return run("search_logs", query=query, service=service, level=level, limit=limit)

    def slow_operations(service: str = "") -> str:
        return run("slow_operations", service=service)

    def slowest_traces(limit: int = 3) -> str:
        return run("slowest_traces", limit=limit)

    def failed_traces(limit: int = 3) -> str:
        return run("failed_traces", limit=limit)

    def get_trace(trace_id: str) -> str:
        return run("get_trace", trace_id=trace_id)

    def list_deploys() -> str:
        return run("list_deploys")

    def diff_config(service: str) -> str:
        return run("diff_config", service=service)

    def container_events() -> str:
        return run("container_events")

    for fn in (get_alert, service_map, list_metrics, query_metric, error_summary, search_logs, slow_operations,
               slowest_traces, failed_traces, get_trace, list_deploys, diff_config, container_events):
        add(fn)
    return server


def main() -> None:
    from .campaign import load_snapshot

    incident = os.environ.get("PAGERLESS_INCIDENT")
    if not incident:
        raise SystemExit("Set PAGERLESS_INCIDENT to the incident id to investigate, e.g. inc-004-deadlock")
    inv = Investigation(load_snapshot(incident), use_service_map=os.environ.get("PAGERLESS_NO_MAP") != "1")
    build_server(inv).run("stdio")
