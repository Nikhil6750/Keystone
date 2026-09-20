"""Runtime resilience: health-aware, strictly bounded task failover, and
verified-history routing evidence, through the real orchestration pipeline."""

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.contracts.enums import AgentCapability, AgentExecutionStatus
from app.contracts.errors import FailureCategory
from app.contracts.routing import RoutingConstraints
from app.contracts.verification import VerificationStatus
from app.engine.executor import StepExecutionError
from app.engine.learning.evidence import build_verified_history_evidence_provider
from app.engine.orchestration.events import OrchestrationEvent, OrchestrationEventType
from app.engine.orchestration.health import AgentHealth
from app.engine.orchestration.models import OrchestrationOutcome, OrchestrationRequest
from app.engine.orchestration.runtime import StaticCandidateProvider
from app.engine.orchestration.service import EndToEndOrchestrationService
from app.engine.registry import ExecutorRegistry
from app.engine.verification.recovery import RecoveryPolicy
from app.persistence.execution_repository import ExecutionHistoryRepository
from app.persistence.models import LearningEventRecord
from app.persistence.service import LearningPersistenceService
from app.resilience.circuit_breaker import CircuitBreakerRegistry
from app.resilience.retry import RetryPolicy
from tests.support.orchestration_fakes import RICH_SUCCESS_OUTPUT, build_candidate

_GOAL = "Build a realtime websocket application with a frontend, a backend API, and tests"
_EMPTY = ("AGENT_OUTPUT_ERROR", "agent produced empty text output")
_QUOTA = ("AGENT_USAGE_LIMIT_ERROR", "usage limit reached")
_CONFIG = ("AGENT_CONFIGURATION_ERROR", "task prompt is invalid")


class _Sink:
    def __init__(self) -> None:
        self.events: list[OrchestrationEvent] = []

    async def on_event(self, event: OrchestrationEvent) -> None:
        self.events.append(event)

    def of(self, kind: OrchestrationEventType) -> list[OrchestrationEvent]:
        return [e for e in self.events if e.event_type == kind]


class _Agent:
    """Fails with `failure` (an `(error_type, message)` pair) on its first
    `fail_times` calls (default: always), otherwise succeeds."""

    def __init__(self, name: str, failure: tuple[str, str] | None = None, fail_times: int = 10**6):
        self.name = name
        self.failure = failure
        self.fail_times = fail_times
        self.calls: list[str] = []

    def execute(self, request: Any) -> dict[str, Any]:
        self.calls.append(request.step_name)
        if self.failure is not None and len(self.calls) <= self.fail_times:
            raise StepExecutionError(self.failure[1], error_type=self.failure[0], retryable=True)
        return {**RICH_SUCCESS_OUTPUT, "metadata": {"execution_mode": "local_cli"}}


def _service(db, agents: dict[str, _Agent], sink: _Sink, **kwargs: Any):
    registry = ExecutorRegistry()
    for name, agent in agents.items():
        registry.register(name, agent)
    breakers = kwargs.pop("circuit_breakers", None) or CircuitBreakerRegistry(
        failure_threshold=3, recovery_timeout_seconds=30.0
    )
    return EndToEndOrchestrationService(
        db=db,
        registry=registry,
        candidate_provider=StaticCandidateProvider(
            agents=tuple(build_candidate(name) for name in agents)
        ),
        circuit_breakers=breakers,
        retry_policy=RetryPolicy(base_delay_seconds=0.01, max_delay_seconds=0.05),
        recovery_policy=RecoveryPolicy(max_attempts=1, allow_reroute=False, allow_retry_same=False),
        event_sink=sink,
        **kwargs,
    )


def _request(agents: list[str], **constraints: Any) -> OrchestrationRequest:
    return OrchestrationRequest.model_validate(
        {
            "request_id": f"req-{uuid.uuid4().hex[:8]}",
            "goal": _GOAL,
            "available_agent_types": agents,
            "available_capabilities": [AgentCapability.CODE_GENERATION],
            "workspace_root": str(Path.cwd()),
            "routing_constraints": RoutingConstraints(**constraints),
        }
    )


async def test_failed_agent_reroutes_to_healthy_agent_and_workflow_completes(db_session):
    bad, good = _Agent("bad", _EMPTY), _Agent("good")
    sink = _Sink()
    service = _service(db_session, {"bad": bad, "good": good}, sink)

    result = await service.orchestrate(_request(["bad", "good"], preferred_agent_types=["bad"]))

    assert bad.calls, "the preferred agent must have been tried first"
    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS
    assert result.issue_codes == ()
    # every task ran to completion on the healthy agent
    assert len(set(good.calls)) == 5
    # the original failure is never hidden
    failures = [e for e in sink.of(OrchestrationEventType.STEP_FAILED) if e.agent_id == "bad"]
    assert failures and "empty text output" in (failures[0].message or "")
    reroutes = sink.of(OrchestrationEventType.TASK_REROUTED)
    assert reroutes and all(
        e.previous_agent_id == "bad" and e.new_agent_id == "good" for e in reroutes
    )
    health = sink.of(OrchestrationEventType.AGENT_HEALTH_CHANGED)
    assert [(e.agent_id, e.status) for e in health][:1] == [("bad", AgentHealth.DEGRADED.value)]
    assert "bad" not in result.selected_agent_types or "good" in result.selected_agent_types


async def test_rerouted_task_participates_in_dependencies(db_session):
    bad, good = _Agent("bad", _EMPTY), _Agent("good")
    sink = _Sink()
    service = _service(db_session, {"bad": bad, "good": good}, sink)
    result = await service.orchestrate(_request(["bad", "good"], preferred_agent_types=["bad"]))

    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS
    order = good.calls
    assert order.index("Integrate frontend and backend") > order.index("Build frontend interface")
    assert order.index("Integrate frontend and backend") > order.index("Build backend API")
    assert order[-1] == "Objective verification"
    # started event of a rerouted task carries the real (>1) attempt number
    starts = [
        e
        for e in sink.of(OrchestrationEventType.STEP_STARTED)
        if e.agent_id == "good" and (e.attempt_number or 0) >= 2
    ]
    assert starts


async def test_circuit_open_agent_is_not_assigned_new_work(db_session):
    breakers = CircuitBreakerRegistry(failure_threshold=1, recovery_timeout_seconds=300.0)
    breakers.get_or_create("bad").record_failure()  # circuit now OPEN
    bad, good = _Agent("bad"), _Agent("good")
    service = _service(db_session, {"bad": bad, "good": good}, _Sink(), circuit_breakers=breakers)

    result = await service.orchestrate(_request(["bad", "good"], preferred_agent_types=["bad"]))

    assert bad.calls == []
    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS


async def test_quota_limited_agent_gets_no_further_work_in_the_run(db_session):
    limited, good = _Agent("limited", _QUOTA, fail_times=1), _Agent("good")
    sink = _Sink()
    service = _service(db_session, {"limited": limited, "good": good}, sink)

    result = await service.orchestrate(
        _request(["limited", "good"], preferred_agent_types=["limited"])
    )

    # even though the agent would succeed from its 2nd call on, it is
    # QUOTA_LIMITED for the rest of this run and receives no new tasks
    assert len(limited.calls) == 1
    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS
    states = [e.status for e in sink.of(OrchestrationEventType.AGENT_HEALTH_CHANGED)]
    assert AgentHealth.QUOTA_LIMITED.value in states


async def test_reroute_limit_prevents_loops(db_session):
    a, b, c = _Agent("a", _EMPTY), _Agent("b", _EMPTY), _Agent("c", _EMPTY)
    sink = _Sink()
    service = _service(db_session, {"a": a, "b": b, "c": c}, sink)

    result = await service.orchestrate(_request(["a", "b", "c"]))

    assert result.outcome != OrchestrationOutcome.VERIFIED_SUCCESS
    # strictly bounded: no task is ever attempted more than its step attempt
    # budget (3) in total, and rerouted at most twice
    calls = a.calls + b.calls + c.calls
    for name in set(calls):
        assert calls.count(name) <= 3
    per_task: dict[str, int] = {}
    for e in sink.of(OrchestrationEventType.TASK_REROUTED):
        per_task[e.task_key] = per_task.get(e.task_key, 0) + 1
    assert per_task and max(per_task.values()) <= 2


async def test_task_side_failures_are_not_rerouted(db_session):
    picky, good = _Agent("picky", _CONFIG), _Agent("good")
    sink = _Sink()
    service = _service(db_session, {"picky": picky, "good": good}, sink)

    result = await service.orchestrate(_request(["picky", "good"], preferred_agent_types=["picky"]))

    # The task that failed for a task-side reason is never handed to another
    # agent. (Dependent tasks may still be moved off `picky` once its retries
    # opened its circuit breaker -- that is circuit-breaker behaviour, not a
    # reroute of the failed task.)
    failed_tasks = {
        e.task_key for e in sink.of(OrchestrationEventType.STEP_FAILED) if e.status == "failed"
    }
    rerouted_tasks = {e.task_key for e in sink.of(OrchestrationEventType.TASK_REROUTED)}
    assert failed_tasks and not (failed_tasks & rerouted_tasks)
    assert result.outcome != OrchestrationOutcome.VERIFIED_SUCCESS


async def test_selected_agent_pool_is_respected_when_failing(db_session):
    only, other = _Agent("only", _EMPTY), _Agent("other")
    sink = _Sink()
    service = _service(db_session, {"only": only, "other": other}, sink)

    result = await service.orchestrate(_request(["only"]))

    assert other.calls == []  # not selected -> never used, even to rescue the run
    assert sink.of(OrchestrationEventType.TASK_REROUTED) == []
    assert result.outcome != OrchestrationOutcome.VERIFIED_SUCCESS


async def test_excluded_agent_is_never_a_reroute_target(db_session):
    bad, banned, good = _Agent("bad", _EMPTY), _Agent("banned"), _Agent("good")
    sink = _Sink()
    service = _service(db_session, {"bad": bad, "banned": banned, "good": good}, sink)

    result = await service.orchestrate(
        _request(
            ["bad", "banned", "good"],
            preferred_agent_types=["bad"],
            excluded_agent_types=["banned"],
        )
    )

    assert banned.calls == []
    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS


def _learning_events(db) -> list:
    repo = ExecutionHistoryRepository()
    return [repo.record_to_domain(r) for r in db.scalars(select(LearningEventRecord)).all()]


async def test_failed_execution_is_never_learned_as_success(db_session):
    bad, good = _Agent("bad", _EMPTY), _Agent("good")
    service = _service(db_session, {"bad": bad, "good": good}, _Sink())
    await service.orchestrate(_request(["bad", "good"], preferred_agent_types=["bad"]))

    events = _learning_events(db_session)
    bad_events = [e for e in events if e.agent_type == "bad"]
    assert bad_events and all(
        e.execution_status is not AgentExecutionStatus.SUCCEEDED for e in bad_events
    )
    assert all(e.failure_category is not None for e in bad_events)

    evidence = build_verified_history_evidence_provider(events)
    assert evidence.overall_metrics("bad").success_count == 0
    assert evidence.overall_metrics("bad").execution_count == len(bad_events)


async def test_verified_success_updates_existing_learning_evidence(db_session):
    good = _Agent("good")
    service = _service(db_session, {"good": good}, _Sink())
    result = await service.orchestrate(_request(["good"]))
    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS

    events = [e for e in _learning_events(db_session) if e.agent_type == "good"]
    assert len(events) == 5
    assert all(e.verification_status is VerificationStatus.PASSED for e in events)
    assert {e.task_type for e in events} != {None}, "task type is recorded for routing"
    assert all(e.duration_ms is not None for e in events)

    evidence = build_verified_history_evidence_provider(events)
    assert evidence.overall_metrics("good").success_count == 5


def test_unverified_execution_success_is_not_a_routing_success():
    from app.engine.learning.events import LearningEvent

    def event(i: int, verification: VerificationStatus | None) -> LearningEvent:
        return LearningEvent(
            event_id=f"e{i}",
            workflow_id="w",
            agent_type="x",
            execution_status=AgentExecutionStatus.SUCCEEDED,
            created_at=datetime.now(UTC),
            attempt_number=1,
            verification_status=verification,
        )

    provider = build_verified_history_evidence_provider(
        [event(1, None), event(2, VerificationStatus.FAILED), event(3, VerificationStatus.PASSED)]
    )
    bucket = provider.overall_metrics("x")
    assert (bucket.execution_count, bucket.success_count) == (3, 1)


async def test_verified_history_ranks_reliable_agent_first_without_hard_locking(db_session):
    persistence = LearningPersistenceService()
    for i in range(8):
        persistence.record_step_attempt_outcome(
            db_session,
            workflow_id="old",
            step_id=f"s-bad-{i}",
            attempt_number=1,
            agent_type="flaky",
            execution_status=AgentExecutionStatus.FAILED,
            failure_category=FailureCategory.PROVIDER_ERROR,
            created_at=datetime.now(UTC),
        )
        persistence.record_step_attempt_outcome(
            db_session,
            workflow_id="old",
            step_id=f"s-good-{i}",
            attempt_number=1,
            agent_type="steady",
            execution_status=AgentExecutionStatus.SUCCEEDED,
            verification_status=VerificationStatus.PASSED,
            created_at=datetime.now(UTC),
        )
    db_session.commit()

    flaky, steady = _Agent("flaky"), _Agent("steady")
    service = _service(db_session, {"flaky": flaky, "steady": steady}, _Sink())
    await service.orchestrate(_request(["flaky", "steady"]))

    assert len(steady.calls) > len(flaky.calls)  # ranking influenced by history
    # ...but not a lock: excluding the historically good agent still routes to flaky
    flaky2, steady2 = _Agent("flaky"), _Agent("steady")
    service2 = _service(db_session, {"flaky": flaky2, "steady": steady2}, _Sink())
    result = await service2.orchestrate(
        _request(["flaky", "steady"], excluded_agent_types=["steady"])
    )
    assert steady2.calls == [] and flaky2.calls
    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS
