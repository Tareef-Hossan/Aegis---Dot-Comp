"""External-framework subprocess backends (Hermes Agent, OpenClaw)."""

from aegis_core.evals.backends.external.hermes_agent import HermesBackend
from aegis_core.evals.backends.external.openclaw import OpenClawBackend

__all__ = ["HermesBackend", "OpenClawBackend"]
