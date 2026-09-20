"""`PassportEvidenceProvider`: the first real implementation of the
existing `RoutingEvidenceProvider` Protocol (`app.engine.routing.evidence`)
-- every implementation before Stage 5A was either `NullEvidenceProvider`
(always reports "no data") or a test fake.

Duck-types the Protocol structurally; no explicit inheritance is required
or declared. `Router`/`app.engine.routing.scorer` are never imported here
and are never modified by Stage 5A -- this module only *supplies* evidence
in the exact shape they already consume, via `Router(evidence=...)`.

A point-in-time snapshot, like `CandidateAgent`: it answers every query
from the `LearningPassport`s supplied at construction, never re-aggregating
or re-querying anything live.
"""

from dataclasses import dataclass, field
from datetime import datetime

from app.contracts.passports import AgentPassportMetricBucket
from app.engine.learning.aggregation import bucket_from_events
from app.engine.learning.events import LearningEvent
from app.engine.learning.passport import LearningPassport, rebuild_all_passports


@dataclass(frozen=True)
class PassportEvidenceProvider:
    """Serves `RoutingEvidenceProvider` evidence from pre-built
    `LearningPassport`s, keyed by `agent_type`."""

    passports: dict[str, LearningPassport] = field(default_factory=dict)

    def overall_metrics(self, agent_type: str) -> AgentPassportMetricBucket | None:
        """All-time execution evidence for `agent_type`, or `None` if there
        is no passport for it at all."""
        passport = self.passports.get(agent_type)
        return passport.overall_metrics if passport is not None else None

    def task_type_metrics(
        self, agent_type: str, task_type: str
    ) -> AgentPassportMetricBucket | None:
        passport = self.passports.get(agent_type)
        if passport is None:
            return None
        return passport.passport.task_type_metrics.get(task_type)

    def repository_metrics(
        self, agent_type: str, repository_id: str
    ) -> AgentPassportMetricBucket | None:
        passport = self.passports.get(agent_type)
        if passport is None:
            return None
        return passport.passport.repository_metrics.get(repository_id)

    def cost_usd_estimate(self, agent_type: str) -> float | None:
        """Only a *real* cost estimate -- the average of actually-known
        `LearningEvent.cost_usd` values that fed this agent's passport, or
        `None` when no execution ever reported a real cost. Never
        fabricated, never defaulted to `0.0`, exactly like
        `NullEvidenceProvider`'s own documented "no credible cost evidence"
        contract (`app.engine.routing.evidence`)."""
        passport = self.passports.get(agent_type)
        return passport.known_cost_usd_average if passport is not None else None


def build_passport_evidence_provider(
    events: list[LearningEvent], *, updated_at: datetime
) -> PassportEvidenceProvider:
    """The full Stage 5A pipeline in one call: raw `LearningEvent`s ->
    `LearningPassport`s (one per `agent_type`) -> a ready-to-use
    `PassportEvidenceProvider` for `Router(evidence=...)`."""
    passports = rebuild_all_passports(events, updated_at=updated_at)
    return PassportEvidenceProvider(passports=passports)


def _verified_bucket(events: list[LearningEvent]) -> AgentPassportMetricBucket:
    """Execution metrics where a *success* means verification PASSED.

    An execution that finished but was never verified, or failed
    verification, is an execution but not a success -- so unverified or
    failed work can never raise an agent's routing reliability."""
    bucket = bucket_from_events(events)
    metrics, verification = bucket.metrics, bucket.verification
    successes = min(verification.verified_success_count, metrics.execution_count)
    failures = min(
        metrics.execution_count - successes,
        metrics.failure_count + verification.verification_failure_count,
    )
    return AgentPassportMetricBucket(
        execution_count=metrics.execution_count,
        success_count=successes,
        failure_count=failures,
        median_latency_ms=metrics.median_latency_ms,
        low_sample_size=metrics.low_sample_size,
    )


@dataclass(frozen=True)
class VerifiedHistoryEvidenceProvider:
    """`RoutingEvidenceProvider` built straight from raw persisted
    `LearningEvent`s (the source of truth), counting VERIFIED successes only.
    Feeds the existing Router's *ranking*; it never gates eligibility."""

    overall: dict[str, AgentPassportMetricBucket] = field(default_factory=dict)
    by_task_type: dict[tuple[str, str], AgentPassportMetricBucket] = field(default_factory=dict)
    by_repository: dict[tuple[str, str], AgentPassportMetricBucket] = field(default_factory=dict)

    def overall_metrics(self, agent_type: str) -> AgentPassportMetricBucket | None:
        return self.overall.get(agent_type)

    def task_type_metrics(
        self, agent_type: str, task_type: str
    ) -> AgentPassportMetricBucket | None:
        return self.by_task_type.get((agent_type, task_type))

    def repository_metrics(
        self, agent_type: str, repository_id: str
    ) -> AgentPassportMetricBucket | None:
        return self.by_repository.get((agent_type, repository_id))

    def cost_usd_estimate(self, agent_type: str) -> float | None:
        return None


def build_verified_history_evidence_provider(
    events: list[LearningEvent],
) -> VerifiedHistoryEvidenceProvider:
    by_agent: dict[str, list[LearningEvent]] = {}
    by_task: dict[tuple[str, str], list[LearningEvent]] = {}
    by_repo: dict[tuple[str, str], list[LearningEvent]] = {}
    for event in events:
        by_agent.setdefault(event.agent_type, []).append(event)
        if event.task_type:
            by_task.setdefault((event.agent_type, event.task_type), []).append(event)
        if event.repository_id:
            by_repo.setdefault((event.agent_type, event.repository_id), []).append(event)
    return VerifiedHistoryEvidenceProvider(
        overall={k: _verified_bucket(v) for k, v in by_agent.items()},
        by_task_type={k: _verified_bucket(v) for k, v in by_task.items()},
        by_repository={k: _verified_bucket(v) for k, v in by_repo.items()},
    )


__all__ = [
    "PassportEvidenceProvider",
    "VerifiedHistoryEvidenceProvider",
    "build_passport_evidence_provider",
    "build_verified_history_evidence_provider",
]
