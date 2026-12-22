"""Agent-to-Agent protocol — Google A2A spec implementation."""

from aegis_core.a2a.client import A2AClient
from aegis_core.a2a.protocol import A2ARequest, A2AResponse, A2ATask, AgentCard
from aegis_core.a2a.server import A2AServer
from aegis_core.a2a.tool import A2AAgentTool

__all__ = [
    "A2AAgentTool",
    "A2AClient",
    "A2ARequest",
    "A2AResponse",
    "A2AServer",
    "A2ATask",
    "AgentCard",
]
