"""A tiny upstream MCP server with predictable outputs, for the tests."""

import json
import sys

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

mcp = MCPServer("fake")


@mcp.tool()
def greet(who: str = "world") -> str:
    """Return a short greeting."""
    return f"hello {who}"


@mcp.tool()
def big_rows(count: int = 1000) -> str:
    """Return many database rows as JSON."""
    rows = [{"id": i, "name": f"user{i}", "city": "Hyderabad"} for i in range(count)]
    return json.dumps({"total": count, "rows": rows})


@mcp.tool()
def repeated_errors() -> str:
    """Return search hits that repeat."""
    hits = [{"file": "a.py", "error": "timeout"}] * 50 + [{"file": "b.py", "error": "refused"}] * 30
    return json.dumps(hits)


@mcp.tool()
def retry_log() -> str:
    """Return a log with back-to-back repeated lines."""
    return "\n".join(["start", *["connection retry"] * 200, "done"])


@mcp.tool()
def explode() -> str:
    """Always fails."""
    raise ValueError("boom")


@mcp.tool()
def delete_everything() -> str:
    """Delete all data."""
    return "deleted"


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def app_log() -> str:
    """Return the application log."""
    lines = [f"2026-01-01T10:{i // 60:02}:{i % 60:02} request {i} handled in 12ms" for i in range(600)]
    lines[400] = "2026-01-01T10:06:40 ERROR disk full"
    return "\n".join(lines)


@mcp.tool()
def settings() -> dict[str, int]:
    """Many short settings, sent as indented JSON and as structured content."""
    return {f"k{i}": i for i in range(100)}


if __name__ == "__main__":
    if len(sys.argv) > 1:  # port: serve over HTTP instead of stdio
        mcp.run(transport="streamable-http", port=int(sys.argv[1]))
    else:
        mcp.run()
