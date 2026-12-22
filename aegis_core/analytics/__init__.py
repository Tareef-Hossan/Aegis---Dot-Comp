"""External anonymous usage analytics.

Sends anonymized events to PostHog so the AegisCore team can measure
setup success, retention, feature usage, and churn — without ever
collecting chat content, prompts, file paths, emails, IPs, or hardware
identifiers.

Distinct from :mod:`aegis_core.telemetry`, which stores local FLOPs and
energy metrics in a SQLite DB and never leaves the machine.

Disable: set ``[analytics] enabled = false`` in ``~/.aegis_core/config.toml``.
"""

from aegis_core.analytics.aggregator import SessionAggregator
from aegis_core.analytics.bridge import EventBridge
from aegis_core.analytics.client import AnalyticsClient
from aegis_core.analytics.identity import (
    get_or_create_anon_id,
    is_analytics_enabled,
    reset_anon_id,
)
from aegis_core.analytics.redaction import hash_id, redact

__all__ = [
    "AnalyticsClient",
    "EventBridge",
    "SessionAggregator",
    "get_or_create_anon_id",
    "is_analytics_enabled",
    "reset_anon_id",
    "redact",
    "hash_id",
]
