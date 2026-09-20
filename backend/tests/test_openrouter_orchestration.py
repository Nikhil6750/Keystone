"""OpenRouter as a real execution agent inside the existing pipeline: selection
modes, failover in both directions, worktree confinement, and learning truth."""

import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.adapters.openai_agent import (
    HttpxChatTransport,
    OpenAICompatibleAgentAdapter,
    OpenAICompatibleConfig,
)
from app.contracts.enums import AgentCapability, AgentStatus
from app.contracts.routing import RoutingConstraints
from app.contracts.verification import VerificationStatus
from app.engine.executor import StepExecutionError
from app.engine.learning.evidence import build_verified_history_evidence_provider
from app.engine.orchestration.events import OrchestrationEvent, OrchestrationEventType
from app.engine.orchestration.models import OrchestrationOutcome, OrchestrationRequest
from app.engine.orchestration.runtime import STATIC_AGENT_DESCRIPTORS, StaticCandidateProvider
from app.engine.orchestration.service import EndToEndOrchestrationService
from app.engine.quality.coordinator import QualityFactoryCoordinator
from app.engine.registry import ExecutorRegistry
from app.engine.routing.availability import CandidateAgent
from app.engine.verification.recovery import RecoveryPolicy
from app.persistence.execution_repository import ExecutionHistoryRepository
from app.persistence.models import LearningEventRecord
from app.resilience.circuit_breaker import CircuitBreakerRegistry, CircuitState
from app.resilience.retry import RetryPolicy

SECRET = "sk-or-v1-ORCH-SECRET-0099887766"
GOAL = "Create answer.py returning 42"

_ANSWER = "def answer():\n    return 42\n"


def _test_file(expected: int) -> str:
    return (
        "import unittest\nfrom answer import answer\n\n"
        "class AnswerTest(unittest.TestCase):\n"
        f"    def test_answer(self):\n        self.assertEqual(answer(), {expected})\n\n"
        "if __name__ == '__main__':\n    unittest.main()\n"
    )


def _model(mode: str = "good"):
    """A scripted 'model': decides its next action from how many tool results
    it has already seen (works for every task, in any order)."""
    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(mode)
        if mode == "429":
            return httpx.Response(429, text=SECRET)
        body = json.loads(request.content)
        seen = sum(1 for m in body["messages"] if m["role"] == "tool")
        expected = 42 if mode == "good" else 0  # "bad" writes a failing test
        plan: list[tuple[str, dict[str, Any]]] = [
            ("write_file", {"path": "answer.py", "content": _ANSWER}),
            ("write_file", {"path": "test_answer.py", "content": _test_file(expected)}),
            ("run_tests", {}),
        ]
        if seen >= len(plan):
            return httpx.Response(
                200,
                json={"model": "vendor/scripted", "choices": [{"message": {"content": "done"}}]},
            )
        name, args = plan[seen]
        call = {
            "id": f"c{seen}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }
        return httpx.Response(
            200,
            json={
                "model": "vendor/scripted",
                "choices": [{"message": {"content": None, "tool_calls": [call]}}],
            },
        )

    handler.hits = hits  # type: ignore[attr-defined]
    return handler


def _openrouter(handler) -> OpenAICompatibleAgentAdapter:
    config = OpenAICompatibleConfig(
        agent_type="openrouter",
        provider_label="OpenRouter",
        base_url="https://openrouter.ai/api/v1",
        model="vendor/scripted",
        api_key_env_var="OPENROUTER_API_KEY",
        max_iterations=10,
    )
    return OpenAICompatibleAgentAdapter(
        config, transport=HttpxChatTransport(httpx_transport=httpx.MockTransport(handler))
    )


class _CliAgent:
    """Stands in for Claude Code: writes the artifacts (or fails)."""

    def __init__(self, fail: tuple[str, str] | None = None) -> None:
        self.fail = fail
        self.calls: list[str] = []
        self.workspaces: list[str] = []

    def execute(self, request: Any) -> dict[str, Any]:
        self.calls.append(request.step_name)
        self.workspaces.append(request.workspace_root)
        if self.fail:
            raise StepExecutionError(self.fail[1], error_type=self.fail[0], retryable=True)
        root = Path(request.workspace_root)
        (root / "answer.py").write_text(_ANSWER)
        (root / "test_answer.py").write_text(_test_file(42))
        return {
            "agent_type": "claude_code",
            "content": "done",
            "metadata": {"execution_mode": "local_cli"},
        }


class _Sink:
    def __init__(self) -> None:
        self.events: list[OrchestrationEvent] = []

    async def on_event(self, event: OrchestrationEvent) -> None:
        self.events.append(event)

    def of(self, kind: OrchestrationEventType) -> list[OrchestrationEvent]:
        return [e for e in self.events if e.event_type == kind]


def _candidate(agent_type: str) -> CandidateAgent:
    return CandidateAgent(
        descriptor=STATIC_AGENT_DESCRIPTORS[agent_type],
        status=AgentStatus.AVAILABLE,
        circuit_state=CircuitState.CLOSED,
    )


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    env = ["-c", "user.email=t@t", "-c", "user.name=t"]
    (root / "README.md").write_text("# r\n")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", *env, "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", *env, "commit", "-qm", "init"], cwd=root, check=True)
    return root


def _service(db, agents: dict[str, Any], sink: _Sink):
    registry = ExecutorRegistry()
    for name, agent in agents.items():
        registry.register(name, agent)
    return EndToEndOrchestrationService(
        db=db,
        registry=registry,
        candidate_provider=StaticCandidateProvider(agents=tuple(_candidate(a) for a in agents)),
        circuit_breakers=CircuitBreakerRegistry(failure_threshold=3, recovery_timeout_seconds=30.0),
        retry_policy=RetryPolicy(base_delay_seconds=0.01, max_delay_seconds=0.05),
        recovery_policy=RecoveryPolicy(max_attempts=1, allow_reroute=False, allow_retry_same=False),
        quality_coordinator=QualityFactoryCoordinator(),
        enable_worktree_isolation=True,
        event_sink=sink,
    )


def _request(root: Path, pool: list[str], **constraints: Any) -> OrchestrationRequest:
    return OrchestrationRequest.model_validate(
        {
            "request_id": f"req-{abs(hash((str(root), tuple(pool)))) % 10**8}",
            "goal": GOAL,
            "available_agent_types": pool,
            "available_capabilities": [AgentCapability.CODE_GENERATION],
            "workspace_root": str(root),
            "routing_constraints": RoutingConstraints(**constraints),
        }
    )


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)


def _events(db) -> list:
    repo = ExecutionHistoryRepository()
    return [repo.record_to_domain(r) for r in db.scalars(select(LearningEventRecord)).all()]


# --- selection modes ----------


async def test_locked_openrouter_alone_executes_and_reaches_verified_success(db_session, tmp_path):
    root = _repo(tmp_path)
    claude = _CliAgent()
    handler = _model()
    sink = _Sink()
    service = _service(
        db_session, {"openrouter": _openrouter(handler), "claude_code": claude}, sink
    )

    result = await service.orchestrate(_request(root, ["openrouter"]))

    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS
    assert result.selected_agent_types == ("openrouter",)
    assert claude.calls == []  # registered and healthy, but not in the locked pool
    assert handler.hits  # the API model really was called
    assert (root / "answer.py").read_text() == _ANSWER  # integrated into the canonical repo
    assert (root / "test_answer.py").is_file()
    assert sink.of(OrchestrationEventType.TASK_REROUTED) == []


async def test_preferred_pool_lets_both_agents_be_valid_candidates_and_nothing_else(
    db_session, tmp_path
):
    root = _repo(tmp_path)
    claude, outsider = _CliAgent(), _CliAgent()
    handler = _model()
    service = _service(
        db_session,
        {"openrouter": _openrouter(handler), "claude_code": claude, "codex": outsider},
        _Sink(),
    )
    result = await service.orchestrate(_request(root, ["claude_code", "openrouter"]))

    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS
    assert set(result.selected_agent_types) <= {"claude_code", "openrouter"}
    assert outsider.calls == []  # never used: not in the selected team
    assert claude.calls or handler.hits


# --- failover both ways ----------


async def test_openrouter_rate_limit_marks_quota_limited_and_reroutes_to_claude(
    db_session, tmp_path
):
    root = _repo(tmp_path)
    claude = _CliAgent()
    sink = _Sink()
    service = _service(
        db_session, {"openrouter": _openrouter(_model("429")), "claude_code": claude}, sink
    )

    result = await service.orchestrate(
        _request(root, ["openrouter", "claude_code"], preferred_agent_types=["openrouter"])
    )

    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS
    health = [(e.agent_id, e.status) for e in sink.of(OrchestrationEventType.AGENT_HEALTH_CHANGED)]
    assert ("openrouter", "QUOTA_LIMITED") in health
    reroutes = sink.of(OrchestrationEventType.TASK_REROUTED)
    assert reroutes and all(
        e.previous_agent_id == "openrouter" and e.new_agent_id == "claude_code" for e in reroutes
    )
    failures = [
        e for e in sink.of(OrchestrationEventType.STEP_FAILED) if e.agent_id == "openrouter"
    ]
    assert failures and "rate limit" in (failures[0].message or "")
    assert SECRET not in json.dumps([e.message for e in sink.events if e.message])


async def test_claude_runtime_failure_reroutes_to_openrouter_which_really_executes(
    db_session, tmp_path
):
    root = _repo(tmp_path)
    claude = _CliAgent(fail=("AGENT_PROCESS_ERROR", "claude exited with code 1"))
    handler = _model()
    sink = _Sink()
    service = _service(
        db_session, {"openrouter": _openrouter(handler), "claude_code": claude}, sink
    )

    result = await service.orchestrate(
        _request(root, ["claude_code", "openrouter"], preferred_agent_types=["claude_code"])
    )

    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS
    reroutes = sink.of(OrchestrationEventType.TASK_REROUTED)
    assert reroutes and all(e.new_agent_id == "openrouter" for e in reroutes)
    assert handler.hits and (root / "answer.py").is_file()


async def test_locked_openrouter_failure_is_reported_never_silently_rerouted(db_session, tmp_path):
    root = _repo(tmp_path)
    claude = _CliAgent()
    sink = _Sink()
    service = _service(
        db_session, {"openrouter": _openrouter(_model("429")), "claude_code": claude}, sink
    )

    result = await service.orchestrate(_request(root, ["openrouter"]))

    assert result.outcome != OrchestrationOutcome.VERIFIED_SUCCESS
    assert claude.calls == [] and sink.of(OrchestrationEventType.TASK_REROUTED) == []
    assert not (root / "answer.py").exists()


# --- confinement inside the real pipeline ----------


async def test_the_api_agent_only_ever_touches_its_task_worktree(db_session, tmp_path):
    root = _repo(tmp_path)
    escapes = root.parent / "escape.txt"

    def escaping(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen = sum(1 for m in body["messages"] if m["role"] == "tool")
        if seen == 0:
            args = {"path": "../../../../escape.txt", "content": "pwned"}
            call = {
                "id": "e",
                "type": "function",
                "function": {"name": "write_file", "arguments": json.dumps(args)},
            }
            return httpx.Response(
                200, json={"choices": [{"message": {"content": None, "tool_calls": [call]}}]}
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": "gave up"}}]})

    service = _service(db_session, {"openrouter": _openrouter(escaping)}, _Sink())
    result = await service.orchestrate(_request(root, ["openrouter"]))

    assert not escapes.exists() and not (root / "escape.txt").exists()
    assert result.outcome != OrchestrationOutcome.VERIFIED_SUCCESS  # it never produced the work


# --- learning: only verification makes a success ----------


async def test_verified_openrouter_work_becomes_verified_learning_evidence(db_session, tmp_path):
    root = _repo(tmp_path)
    service = _service(db_session, {"openrouter": _openrouter(_model())}, _Sink())
    result = await service.orchestrate(_request(root, ["openrouter"]))
    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS

    events = [e for e in _events(db_session) if e.agent_type == "openrouter"]
    assert events and all(e.verification_status is VerificationStatus.PASSED for e in events)
    assert all(e.duration_ms is not None and e.task_type for e in events)
    bucket = build_verified_history_evidence_provider(events).overall_metrics("openrouter")
    assert bucket.success_count == len(events) > 0


async def test_an_api_call_that_returned_ok_but_failed_verification_is_not_a_success(
    db_session, tmp_path
):
    root = _repo(tmp_path)
    service = _service(db_session, {"openrouter": _openrouter(_model("bad"))}, _Sink())
    result = await service.orchestrate(_request(root, ["openrouter"]))

    assert result.outcome != OrchestrationOutcome.VERIFIED_SUCCESS
    assert not (root / "answer.py").exists()  # unverified work never reaches the canonical repo
    events = [e for e in _events(db_session) if e.agent_type == "openrouter"]
    assert events, "the attempts are recorded"
    assert not any(e.verification_status is VerificationStatus.PASSED for e in events)
    bucket = build_verified_history_evidence_provider(events).overall_metrics("openrouter")
    assert bucket.success_count == 0 and bucket.execution_count == len(events)


async def test_failed_api_execution_is_recorded_as_a_failure_with_a_category(db_session, tmp_path):
    root = _repo(tmp_path)
    service = _service(db_session, {"openrouter": _openrouter(_model("429"))}, _Sink())
    await service.orchestrate(_request(root, ["openrouter"]))
    events = [e for e in _events(db_session) if e.agent_type == "openrouter"]
    assert events and all(e.failure_category is not None for e in events)
    assert all(e.verification_status is not VerificationStatus.PASSED for e in events)
