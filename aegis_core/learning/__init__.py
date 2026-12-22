"""Learning primitive -- router policies, reward functions, learning."""

from __future__ import annotations

from aegis_core.learning._stubs import (
    QueryAnalyzer,
    RewardFunction,
    RouterPolicy,
    RoutingContext,
)
from aegis_core.learning.agents.agent_evolver import AgentConfigEvolver
from aegis_core.learning.learning_orchestrator import LearningOrchestrator
from aegis_core.learning.optimize.llm_optimizer import LLMOptimizer
from aegis_core.learning.optimize.optimizer import OptimizationEngine
from aegis_core.learning.optimize.store import OptimizationStore
from aegis_core.learning.routing.complexity import (
    ComplexityQueryAnalyzer,
    score_complexity,
)
from aegis_core.learning.routing.heuristic_reward import HeuristicRewardFunction
from aegis_core.learning.routing.router import (
    HeuristicRouter,
    build_routing_context,
)
from aegis_core.learning.training.data import TrainingDataMiner
from aegis_core.learning.training.lora import HAS_TORCH, LoRATrainer, LoRATrainingConfig


def ensure_registered() -> None:
    """Ensure all learning policies are registered in RouterPolicyRegistry."""
    from aegis_core.learning.routing.heuristic_policy import (
        ensure_registered as _reg_heuristic,
    )

    _reg_heuristic()

    from aegis_core.learning.routing.learned_router import (
        ensure_registered as _reg_learned,
    )

    _reg_learned()

    # Intelligence training (optional deps)
    try:
        import aegis_core.learning.intelligence  # noqa: F401
    except ImportError:
        pass

    # Orchestrator-specific training (optional deps)
    try:
        import aegis_core.learning.intelligence.orchestrator  # noqa: F401
    except ImportError:
        pass

    # Agent optimizers (optional deps)
    try:
        import aegis_core.learning.agents.dspy_optimizer  # noqa: F401
    except ImportError:
        pass
    try:
        import aegis_core.learning.agents.gepa_optimizer  # noqa: F401
    except ImportError:
        pass
    try:
        import aegis_core.learning.agents.ace_optimizer  # noqa: F401
    except ImportError:
        pass


__all__ = [
    "AgentConfigEvolver",
    "ComplexityQueryAnalyzer",
    "HAS_TORCH",
    "HeuristicRewardFunction",
    "HeuristicRouter",
    "LLMOptimizer",
    "LearningOrchestrator",
    "LoRATrainer",
    "LoRATrainingConfig",
    "OptimizationEngine",
    "OptimizationStore",
    "QueryAnalyzer",
    "RewardFunction",
    "RouterPolicy",
    "RoutingContext",
    "TrainingDataMiner",
    "build_routing_context",
    "ensure_registered",
    "score_complexity",
]
