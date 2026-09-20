"""Regressions for execution/failure observability revealed by a real run:
a failed backend task must surface a safe reason, must block its dependents
(without serialising independent work), must never leave a misleading
"verification passed"/"ACCEPTED" verdict, and attempt/recovery statistics
must reflect what really happened."""

import io
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import cli
from app.contracts.verification import VerificationStatus
from app.engine.executor import StepExecutionError
from app.engine.orchestration.events import OrchestrationEvent, OrchestrationEventType
from app.engine.orchestration.models import OrchestrationOutcome
from app.engine.verification.recovery import RecoveryPolicy
from app.models.enums import StepStatus
from tests.support.orchestration_fakes import RICH_SUCCESS_OUTPUT
from tests.test_orchestration_workspace_evidence import _request, _service

_GOAL = "Build a realtime websocket application with a frontend, a backend API, and tests"
_REASON = "codex exited with code 1: model needs a newer CLI"


class _Sink:
    def __init__(self) -> None:
        self.events: list[OrchestrationEvent] = []

    async def on_event(self, event: OrchestrationEvent) -> None:
        self.events.append(event)

    def of(self, kind: OrchestrationEventType) -> list[OrchestrationEvent]:
        return [e for e in self.events if e.event_type == kind]


class _BackendFailsExecutor:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error or StepExecutionError(_REASON, error_type="AGENT_PROCESS_ERROR")
        self.calls: list[str] = []

    def execute(self, request: Any) -> dict[str, Any]:
        self.calls.append(request.step_name)
        if "backend API" in request.step_name:
            raise self.error
        return {**RICH_SUCCESS_OUTPUT, "metadata": {"execution_mode": "local_cli"}}


class _AllOkExecutor:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def execute(self, request: Any) -> dict[str, Any]:
        self.calls.append(request.step_name)
        return {**RICH_SUCCESS_OUTPUT, "metadata": {"execution_mode": "local_cli"}}


def _no_recovery() -> RecoveryPolicy:
    return RecoveryPolicy(max_attempts=1, allow_reroute=False, allow_retry_same=False)


async def _run(db_session: Any, executor: Any) -> tuple[Any, _Sink]:
    sink = _Sink()
    service = _service(
        db_session, executor=executor, event_sink=sink, recovery_policy=_no_recovery()
    )
    result = await service.orchestrate(_request(str(Path.cwd()), goal=_GOAL))
    return result, sink


async def test_failed_task_blocks_dependents_but_not_independent_work(db_session):
    executor = _BackendFailsExecutor()
    result, sink = await _run(db_session, executor)

    assert "Integrate frontend and backend" not in executor.calls
    assert "Objective verification" not in executor.calls
    assert "Write test suite" in executor.calls  # independent: parallelism preserved
    assert result.outcome != OrchestrationOutcome.VERIFIED_SUCCESS

    skipped = {
        e.task_key: e for e in sink.of(OrchestrationEventType.STEP_FAILED) if e.status == "skipped"
    }
    assert set(skipped) == {"T4", "T5"}
    assert "T2" in (skipped["T4"].message or "")
    assert skipped["T4"].reason_category == "dependency_failed"


async def test_failed_task_event_carries_a_safe_actionable_reason(db_session):
    _, sink = await _run(db_session, _BackendFailsExecutor())
    failed = [e for e in sink.of(OrchestrationEventType.STEP_FAILED) if e.status == "failed"]
    assert [e.task_key for e in failed] == ["T2"]
    assert failed[0].message == _REASON
    assert failed[0].reason_category == "AGENT_PROCESS_ERROR"


async def test_unexpected_exception_text_is_never_exposed(db_session):
    _, sink = await _run(
        db_session, _BackendFailsExecutor(RuntimeError("token sk-secret-123 leaked"))
    )
    failed = [e for e in sink.of(OrchestrationEventType.STEP_FAILED) if e.status == "failed"]
    assert failed and "sk-secret" not in (failed[0].message or "")


async def test_partial_scope_pass_is_never_presented_as_verified(db_session):
    result, sink = await _run(db_session, _BackendFailsExecutor())

    assert result.outcome == OrchestrationOutcome.RUNTIME_FAILURE
    assert result.verification_status != VerificationStatus.PASSED
    assert "REQUIRED_TASKS_UNRESOLVED" in result.issue_codes
    assert result.quality_verdict_status is None
    assert result.recovery_used is False
    assert result.recovery_action is None  # no real recovery decision was made
    (completed,) = sink.of(OrchestrationEventType.VERIFICATION_COMPLETED)
    assert completed.verification_status != "passed"
    assert "T2" in (completed.message or "")


async def test_attempt_count_reflects_real_attempts(db_session):
    executor = _BackendFailsExecutor()
    result, _ = await _run(db_session, executor)
    # T1, T2 (failed) and T3 actually ran; T4/T5 were never attempted.
    assert len(executor.calls) == 3
    assert result.attempt_count == 3


async def test_all_tasks_run_in_dependency_order_when_nothing_fails(db_session):
    executor = _AllOkExecutor()
    result, _ = await _run(db_session, executor)
    assert len(executor.calls) == 5 and result.attempt_count == 5
    assert executor.calls.index("Integrate frontend and backend") > executor.calls.index(
        "Build backend API"
    )
    assert executor.calls[-1] == "Objective verification"


async def test_blocked_steps_are_skipped_not_succeeded(db_session):
    result, _ = await _run(db_session, _BackendFailsExecutor())
    from app.services import workflow_service

    workflow = workflow_service.get_workflow(db_session, result.workflow_id)
    db_session.refresh(workflow)
    by_name = {s.name: s.status for s in workflow.steps}
    assert by_name["Integrate frontend and backend"] == StepStatus.SKIPPED
    assert by_name["Objective verification"] == StepStatus.SKIPPED
    assert by_name["Build backend API"] == StepStatus.FAILED


def _event(kind: OrchestrationEventType, **fields: Any) -> OrchestrationEvent:
    return OrchestrationEvent(
        event_id="e",
        execution_id="x",
        sequence=fields.pop("sequence", 1),
        event_type=kind,
        timestamp=datetime.now(UTC),
        **fields,
    )


def test_cli_shows_failure_reason_and_skips_with_real_names() -> None:
    buf = io.StringIO()
    renderer = cli.Renderer(
        out=buf, verbose=True, titles={"T2": "Build backend API", "T4": "Integrate"}
    )
    renderer.handle(
        _event(
            OrchestrationEventType.STEP_FAILED,
            sequence=1,
            task_key="T2",
            agent_id="codex",
            status="failed",
            message=_REASON,
        )
    )
    renderer.handle(
        _event(
            OrchestrationEventType.STEP_FAILED,
            sequence=2,
            task_key="T4",
            agent_id="claude_code",
            status="skipped",
            message="not run: required task failed (T2)",
        )
    )
    text = buf.getvalue()
    assert "[FAIL]    T2 · Build backend API" in text
    assert "Agent: Codex" in text
    assert f"Reason: {_REASON}" in text
    assert "[SKIP]    T4 · Integrate" in text
    assert "Reason: not run: required task failed (T2)" in text
    assert renderer.step_status == {"T2": "failed", "T4": "failed"}


class _MixedExecutor:
    """T1 (frontend) and T3 (tests) fail; T2 (backend) succeeds."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def execute(self, request: Any) -> dict[str, Any]:
        self.calls.append(request.step_name)
        if request.step_name in ("Build frontend interface", "Write test suite"):
            raise StepExecutionError(
                "agent produced empty text output", error_type="AGENT_OUTPUT_ERROR"
            )
        return {**RICH_SUCCESS_OUTPUT, "metadata": {"execution_mode": "local_cli"}}


async def test_only_actually_unresolved_tasks_are_reported_in_a_mixed_run(db_session):
    """Real-run regression: T1/T3 failed, T2 succeeded, T4/T5 skipped. The
    unresolved set must come from authoritative persisted step states, not
    the orchestrator session's stale snapshot (which listed T1-T5)."""
    result, sink = await _run(db_session, _MixedExecutor())

    (completed,) = sink.of(OrchestrationEventType.VERIFICATION_COMPLETED)
    unresolved = completed.message or ""
    assert "T1" in unresolved and "T3" in unresolved
    assert "T4" in unresolved and "T5" in unresolved
    assert "T2" not in unresolved
    assert result.outcome == OrchestrationOutcome.RUNTIME_FAILURE
    assert any("T1, T3, T4, T5" in w for w in result.warnings)


def test_cli_renders_reroute_health_and_second_attempt() -> None:
    buf = io.StringIO()
    renderer = cli.Renderer(out=buf, verbose=True, titles={"T1": "Build frontend"})
    renderer.handle(
        _event(
            OrchestrationEventType.STEP_FAILED,
            sequence=1,
            task_key="T1",
            agent_id="antigravity",
            status="failed",
            message="agent produced empty text output",
        )
    )
    renderer.handle(
        _event(
            OrchestrationEventType.AGENT_HEALTH_CHANGED,
            sequence=2,
            agent_id="antigravity",
            status="DEGRADED",
        )
    )
    renderer.handle(
        _event(
            OrchestrationEventType.TASK_REROUTED,
            sequence=3,
            task_key="T1",
            previous_agent_id="antigravity",
            new_agent_id="claude_code",
        )
    )
    renderer.handle(
        _event(
            OrchestrationEventType.STEP_STARTED,
            sequence=4,
            task_key="T1",
            agent_id="claude_code",
            attempt_number=2,
        )
    )
    renderer.handle(
        _event(
            OrchestrationEventType.STEP_COMPLETED,
            sequence=5,
            task_key="T1",
            agent_id="claude_code",
        )
    )
    text = buf.getvalue()
    for expected in (
        "[FAIL]    T1 · Build frontend",
        "Agent: Antigravity",
        "Reason: agent produced empty text output",
        "Agent health: Antigravity -> DEGRADED",
        "[REROUTE] T1 · Build frontend",
        "From: Antigravity",
        "To: Claude Code",
        "Attempt: 2",
        "[DONE]    T1 · Build frontend",
    ):
        assert expected in text
    assert renderer.step_status == {"T1": "completed"}
