"""epigram MCP server (`epigram mcp`): stdio JSON-RPC 2.0, standard library only. See `epigram.mcp.server` for the protocol."""

from epigram.mcp.server import PROTOCOL_VERSIONS, Server, serve_stdio

__all__ = ["PROTOCOL_VERSIONS", "Server", "serve_stdio"]
