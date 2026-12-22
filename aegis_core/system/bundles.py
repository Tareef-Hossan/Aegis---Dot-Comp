"""Bundle dataclasses that group cohesive subsystems of AegisSystem."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from aegis_core.agents._stubs import BaseAgent
    from aegis_core.agents.executor import AgentExecutor
    from aegis_core.agents.manager import AgentManager
    from aegis_core.agents.scheduler import AgentScheduler
    from aegis_core.scheduler.scheduler import TaskScheduler
    from aegis_core.scheduler.store import SchedulerStore
    from aegis_core.security.audit import AuditLogger
    from aegis_core.security.boundary import BoundaryGuard
    from aegis_core.security.capabilities import CapabilityPolicy
    from aegis_core.telemetry.gpu_monitor import GpuMonitor
    from aegis_core.telemetry.store import TelemetryStore
    from aegis_core.traces.collector import TraceCollector
    from aegis_core.traces.store import TraceStore


@dataclass
class SecurityContext:
    """Security policy, audit, and boundary enforcement."""

    capability_policy: Optional[CapabilityPolicy] = None
    audit_logger: Optional[AuditLogger] = None
    boundary_guard: Optional[BoundaryGuard] = None
    rate_limiter: Optional[Any] = None


@dataclass
class Observability:
    """Telemetry, traces, and hardware monitoring."""

    telemetry_store: Optional[TelemetryStore] = None
    trace_store: Optional[TraceStore] = None
    trace_collector: Optional[TraceCollector] = None
    gpu_monitor: Optional[GpuMonitor] = None


@dataclass
class AgentRuntime:
    """Active agent and agent lifecycle managers."""

    agent: Optional[BaseAgent] = None
    agent_name: str = ""
    manager: Optional[AgentManager] = None
    scheduler: Optional[AgentScheduler] = None
    executor: Optional[AgentExecutor] = None


@dataclass
class Scheduling:
    """Task scheduler and its persistent store."""

    store: Optional[SchedulerStore] = None
    runner: Optional[TaskScheduler] = None
