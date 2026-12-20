"""MCP resources: ``research://sources`` (M0, LLD-search-v2 2.3) and ``research://status``
(M1, LLD-health-v3 2.2)."""

from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter

from research_mcp.mcp_app.server import Services
from research_mcp.sources.registry import SourceView

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer


def register(mcp: "MCPServer[Any]", services: Services) -> None:
    # @spec SRC-8
    @mcp.resource("research://sources", mime_type="application/json")
    async def sources() -> str:
        """Every source with its state and, when it cannot run, the exact fix.

        Async so it runs on the event loop: mcp 2.x runs a sync handler on a worker
        thread, and the registry is not shared across threads."""
        views = services.registry.view()
        return TypeAdapter(list[SourceView]).dump_json(views).decode()

    # @spec HLTH-42
    @mcp.resource("research://status", mime_type="application/json")
    async def status() -> str:
        """The ``OpsSummary`` of ``ops_status`` as JSON text, redacted: no secret and no
        fingerprint. Raises when the status service is not wired, so the client gets the
        SDK's resource error rather than an empty summary."""
        if services.status is None:
            raise RuntimeError("the status service is not configured")
        from research_mcp.mcp_app.tools_ops import redacted_json

        return redacted_json(await services.status.ops_summary(), services.redactor)
