"""Benchmarking framework for AegisCore inference engines."""

from __future__ import annotations

from aegis_core.bench._stubs import BaseBenchmark, BenchmarkResult, BenchmarkSuite
from aegis_core.core.registry import BenchmarkRegistry


def ensure_registered() -> None:
    """Ensure all benchmark implementations are registered."""
    from aegis_core.bench.energy import ensure_registered as _reg_energy
    from aegis_core.bench.latency import ensure_registered as _reg_latency
    from aegis_core.bench.throughput import ensure_registered as _reg_throughput

    _reg_latency()
    _reg_throughput()
    _reg_energy()


# Trigger registration on import
ensure_registered()

__all__ = [
    "BaseBenchmark",
    "BenchmarkRegistry",
    "BenchmarkResult",
    "BenchmarkSuite",
    "ensure_registered",
]
