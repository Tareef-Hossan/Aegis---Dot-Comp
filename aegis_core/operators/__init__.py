"""Operators — persistent, scheduled autonomous agents."""

from aegis_core.operators.loader import load_operator
from aegis_core.operators.manager import OperatorManager
from aegis_core.operators.types import OperatorManifest

__all__ = ["OperatorManifest", "OperatorManager", "load_operator"]
