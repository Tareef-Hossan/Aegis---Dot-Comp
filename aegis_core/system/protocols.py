"""Structural protocols for substituting fakes in place of AegisSystem."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, List, Optional, Protocol

if TYPE_CHECKING:
    from aegis_core.core.config import AegisConfig
    from aegis_core.core.events import EventBus
    from aegis_core.engine._stubs import InferenceEngine
    from aegis_core.security.capabilities import CapabilityPolicy
    from aegis_core.sessions.session import SessionStore
    from aegis_core.tools._stubs import BaseTool
    from aegis_core.tools.storage._stubs import MemoryBackend
    from aegis_core.traces.collector import TraceCollector
    from aegis_core.traces.store import TraceStore


class OrchestratorDeps(Protocol):
    """Minimum surface of AegisSystem that QueryOrchestrator depends on.

    Tests can satisfy this with a lightweight class — no need to construct
    the full AegisSystem dataclass or materialize every subsystem.
    """

    config: AegisConfig
    bus: EventBus
    engine: InferenceEngine
    engine_key: str
    model: str
    agent_name: str
    tools: List[BaseTool]
    memory_backend: Optional[MemoryBackend]
    capability_policy: Optional[CapabilityPolicy]
    rate_limiter: Optional[Any]
    session_store: Optional[SessionStore]
    trace_store: Optional[TraceStore]
    trace_collector: Optional[TraceCollector]  # written by _run_agent

    # Optional attribute (getattr with default) — declared for type clarity.
    _skill_few_shot_examples: Any
