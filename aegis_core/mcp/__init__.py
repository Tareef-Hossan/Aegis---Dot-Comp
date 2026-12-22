"""MCP (Model Context Protocol) layer for AegisCore."""

from aegis_core.mcp.client import MCPClient
from aegis_core.mcp.protocol import MCPError, MCPNotification, MCPRequest, MCPResponse
from aegis_core.mcp.server import MCPServer
from aegis_core.mcp.transport import (
    InProcessTransport,
    MCPTransport,
    SSETransport,
    StdioTransport,
    StreamableHTTPTransport,
)

__all__ = [
    "MCPClient",
    "MCPError",
    "MCPNotification",
    "MCPRequest",
    "MCPResponse",
    "MCPServer",
    "MCPTransport",
    "InProcessTransport",
    "SSETransport",
    "StdioTransport",
    "StreamableHTTPTransport",
]
