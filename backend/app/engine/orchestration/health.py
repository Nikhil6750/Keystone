"""Execution-time agent health + bounded task failover.

A *connection* check only proves a runtime can answer a trivial prompt; it
says nothing about whether the runtime can actually complete real work. This
module tracks what really happened during **this** orchestration run and
lets `WorkflowEngine` move a task off a runtime that just failed for an
agent-side reason onto another eligible one.

Deliberately small and provider-neutral: it classifies by the stable
`StepExecutionError.error_type` codes the adapters already raise, never by
provider name. It owns no scheduling, routing or verification logic -- the
engine decides *when*, `select_alternative` (supplied by the orchestration
service, backed by the existing `Router`) decides *who*, and this module
only remembers health and enforces a strict reroute budget.
"""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from app.resilience.circuit_breaker import CircuitState


class AgentHealth(StrEnum):
    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    QUOTA_LIMITED = "QUOTA_LIMITED"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    UNAVAILABLE = "UNAVAILABLE"
    CIRCUIT_OPEN = "CIRCUIT_OPEN"


# error_type (adapter/engine code) -> health state the failure implies.
# Only agent/runtime-side problems appear here; a task-side problem
# (e.g. AGENT_CONFIGURATION_ERROR, AGENT_PERMISSION_ERROR, invalid output
# schema) is deliberately absent: another agent would fail identically, so
# it is never rerouted.
_HEALTH_BY_ERROR_TYPE: dict[str, AgentHealth] = {
    "AGENT_OUTPUT_ERROR": AgentHealth.DEGRADED,
    "AGENT_PROCESS_ERROR": AgentHealth.DEGRADED,
    "AGENT_TIMEOUT": AgentHealth.DEGRADED,
    "AGENT_USAGE_LIMIT_ERROR": AgentHealth.QUOTA_LIMITED,
    "AGENT_AUTHENTICATION_ERROR": AgentHealth.AUTH_REQUIRED,
    "AGENT_UNAVAILABLE": AgentHealth.UNAVAILABLE,
    "AGENT_EXECUTOR_NOT_REGISTERED": AgentHealth.UNAVAILABLE,
    "CIRCUIT_BREAKER_OPEN": AgentHealth.CIRCUIT_OPEN,
}

DEFAULT_MAX_REROUTES_PER_TASK = 2


def health_for_error(error_type: str | None) -> AgentHealth | None:
    """The health state an error implies, or `None` if it is not a
    recoverable runtime failure (i.e. must not be rerouted)."""
    if error_type is None:
        return None
    return _HEALTH_BY_ERROR_TYPE.get(error_type.strip().upper())


class AgentHealthTracker:
    """Run-scoped execution health. Only *evidence from this run* moves an
    agent off HEALTHY; a success moves it back."""

    def __init__(self) -> None:
        self._state: dict[str, AgentHealth] = {}

    def state(self, agent_type: str) -> AgentHealth:
        return self._state.get(agent_type, AgentHealth.HEALTHY)

    def record_failure(
        self, agent_type: str, health: AgentHealth
    ) -> tuple[AgentHealth, AgentHealth] | None:
        """Returns `(old, new)` when the state actually changed."""
        old = self.state(agent_type)
        if old is health:
            return None
        self._state[agent_type] = health
        return old, health

    def record_success(self, agent_type: str) -> tuple[AgentHealth, AgentHealth] | None:
        old = self.state(agent_type)
        if old is AgentHealth.HEALTHY:
            return None
        self._state[agent_type] = AgentHealth.HEALTHY
        return old, AgentHealth.HEALTHY


@dataclass(frozen=True)
class HealthChange:
    agent_type: str
    old: AgentHealth
    new: AgentHealth
    reason: str


@dataclass(frozen=True)
class FailoverDecision:
    """What the engine should do after one step failure."""

    health_change: HealthChange | None = None
    new_agent_type: str | None = None  # None => do not reroute
    reason: str = ""


AlternativeSelector = Callable[[str, str, frozenset[str]], str | None]
"""`(task_key, current_agent_type, agents_to_avoid) -> agent_type | None`."""


class AgentFailover:
    """Per-run failover policy: health tracking + strictly bounded reroutes.

    Bounds (loop prevention): at most `max_reroutes_per_task` reroutes for
    one task, and a task never returns to an agent that already failed it.
    """

    def __init__(
        self,
        *,
        select_alternative: AlternativeSelector,
        circuit_state: Callable[[str], CircuitState],
        tracker: AgentHealthTracker | None = None,
        max_reroutes_per_task: int = DEFAULT_MAX_REROUTES_PER_TASK,
    ) -> None:
        self.tracker = tracker or AgentHealthTracker()
        self._select = select_alternative
        self._circuit_state = circuit_state
        self._max = max_reroutes_per_task
        self._reroutes: dict[str, int] = {}
        self._failed_on: dict[str, set[str]] = {}

    # -- queries ------------------------------------------------------------

    def is_routable(self, agent_type: str) -> bool:
        return (
            self.tracker.state(agent_type) is AgentHealth.HEALTHY
            and self._circuit_state(agent_type) is not CircuitState.OPEN
        )

    def unroutable_agents(self, candidates: frozenset[str]) -> frozenset[str]:
        return frozenset(a for a in candidates if not self.is_routable(a))

    def reroute_count(self, task_key: str) -> int:
        return self._reroutes.get(task_key, 0)

    # -- decisions ----------------------------------------------------------

    def on_step_failure(
        self, *, task_key: str, agent_type: str, error_type: str | None, message: str
    ) -> FailoverDecision:
        health = health_for_error(error_type)
        if health is None:
            return FailoverDecision()  # task-side failure: never rerouted
        change = self.tracker.record_failure(agent_type, health)
        health_change = HealthChange(agent_type, change[0], change[1], message) if change else None
        self._failed_on.setdefault(task_key, set()).add(agent_type)
        return FailoverDecision(
            health_change=health_change,
            new_agent_type=self._pick(task_key, agent_type),
            reason=message,
        )

    def on_step_success(self, agent_type: str) -> HealthChange | None:
        change = self.tracker.record_success(agent_type)
        return HealthChange(agent_type, change[0], change[1], "task completed") if change else None

    def before_start(self, *, task_key: str, agent_type: str) -> FailoverDecision:
        """Proactive: a pending task whose assigned agent has meanwhile become
        unroutable is moved *before* it burns an attempt on it."""
        if self.is_routable(agent_type):
            return FailoverDecision()
        state = self.tracker.state(agent_type)
        if state is AgentHealth.HEALTHY:
            state = AgentHealth.CIRCUIT_OPEN
        return FailoverDecision(
            new_agent_type=self._pick(task_key, agent_type),
            reason=f"assigned agent is {state.value}",
        )

    def can_reroute(self, *, task_key: str, agent_type: str, error_type: str | None) -> bool:
        """Side-effect-free peek: would a failure of this kind be rerouted?"""
        if health_for_error(error_type) is None:
            return False
        if self.reroute_count(task_key) >= self._max:
            return False
        avoid = frozenset(self._failed_on.get(task_key, set()) | {agent_type})
        chosen = self._select(task_key, agent_type, avoid)
        return chosen is not None and chosen not in avoid and self.is_routable(chosen)

    def blocks_execution(self, agent_type: str) -> bool:
        """Failures that cannot be cleared by an automatic in-run attempt."""
        return self.tracker.state(agent_type) in (
            AgentHealth.QUOTA_LIMITED,
            AgentHealth.AUTH_REQUIRED,
            AgentHealth.UNAVAILABLE,
        )

    def _pick(self, task_key: str, agent_type: str) -> str | None:
        if self.reroute_count(task_key) >= self._max:
            return None
        avoid = frozenset(self._failed_on.get(task_key, set()) | {agent_type})
        chosen = self._select(task_key, agent_type, avoid)
        if chosen is None or chosen in avoid or not self.is_routable(chosen):
            return None
        self._reroutes[task_key] = self.reroute_count(task_key) + 1
        return chosen


__all__ = [
    "DEFAULT_MAX_REROUTES_PER_TASK",
    "AgentFailover",
    "AgentHealth",
    "AgentHealthTracker",
    "FailoverDecision",
    "HealthChange",
    "health_for_error",
]
