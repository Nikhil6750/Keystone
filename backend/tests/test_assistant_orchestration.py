"""End-to-end assistant pipeline with deterministic fake agents: agent
planning (and its fallback), concurrent execution in isolated worktrees,
dependency ordering, integration-scoped verification, project checks with
one repair pass, working-tree delivery, cancellation, and refusal without
isolation. Real git and real check subprocesses; no real coding agents."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.orm import Session

from app.adapters.cancellation import CancelScope, enter_scope
from app.adapters.exceptions import AgentProcessError, AgentUsageLimitError
from app.adapters.process_runner import _run_bounded
from app.assistant.planner import (
    AgentPlanningError,
    AgentPlanProposal,
    AgentPlanResult,
    proposal_to_plan,
)
from app.engine.executor import StepExecutionError, StepExecutionRequest
from app.engine.orchestration.models import OrchestrationOutcome, OrchestrationRequest
from app.engine.orchestration.runtime import StaticCandidateProvider
from app.engine.orchestration.service import EndToEndOrchestrationService
from app.engine.registry import ExecutorRegistry
from app.engine.verification.recovery import RecoveryPolicy
from app.resilience.circuit_breaker import CircuitBreakerRegistry
from app.resilience.retry import RetryPolicy
from tests.support.orchestration_fakes import build_candidate

GIT_ID = ["-c", "user.email=test@localhost", "-c", "user.name=Test"]
AGENTS = ["claude_code", "codex"]


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *GIT_ID, *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout


def _repo(root: Path, **files: str) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "baseline")


class FakePlanner:
    def __init__(self, tasks: list[dict[str, object]] | None, fail: bool = False) -> None:
        self.tasks = tasks
        self.fail = fail
        self.calls = 0

    def plan(
        self,
        *,
        goal: str,
        workspace_root: str,
        available_agents: list[str],
        conversation_context: str | None = None,
        references: list[str] | None = None,
    ) -> AgentPlanResult:
        self.calls += 1
        if self.fail:
            raise AgentPlanningError("Claude Code: not json")
        proposal = AgentPlanProposal.model_validate({"summary": "s", "tasks": self.tasks})
        plan = proposal_to_plan(
            proposal,
            goal=goal,
            available_agents=available_agents,
            conversation_context=conversation_context,
            references=list(references or []),
            planner_agent="claude_code",
        )
        return AgentPlanResult(plan=plan, planner_agent="claude_code", summary="s")


@dataclass
class Timeline:
    lock: threading.Lock = field(default_factory=threading.Lock)
    active: int = 0
    max_active: int = 0
    events: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class FakeAgent:
    """Writes each planned target file in its own isolated worktree."""

    name: str
    timeline: Timeline
    delay: float = 0.3
    behaviour: dict[str, str] = field(default_factory=dict)  # task title -> fail|noop|block|content
    calls: list[StepExecutionRequest] = field(default_factory=list)
    seen: dict[str, list[str]] = field(default_factory=dict)
    ready_together: threading.Barrier | None = None

    def execute(self, request: StepExecutionRequest) -> dict[str, object]:
        self.calls.append(request)
        title = str(request.step_input.get("objective"))
        with self.timeline.lock:
            self.timeline.active += 1
            self.timeline.max_active = max(self.timeline.max_active, self.timeline.active)
            self.timeline.events.append(("start", title))
        try:
            if self.ready_together is not None:
                self.ready_together.wait(timeout=30)
            mode = self.behaviour.get(title, "")
            if mode == "block":
                # A real child process, so cancellation must kill it.
                _run_bounded(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    stdin=subprocess.DEVNULL,
                    timeout=120,
                )
            time.sleep(self.delay)
            if mode == "fail":
                raise StepExecutionError(f"{self.name} could not finish {title}")
            if mode == "limit":
                raise AgentUsageLimitError(f"{self.name}: usage limit reached")
            if mode == "crash":
                raise AgentProcessError(f"{self.name} exited with code 1")
            deps_seen = [
                str(f)
                for f in (request.step_input.get("dependency_files_probe") or [])
                if (Path(request.workspace_root or "") / str(f)).exists()
            ]
            self.seen[title] = deps_seen
            assert request.workspace_root is not None
            root = Path(request.workspace_root)
            if mode != "noop":
                for rel in request.step_input.get("target_files") or []:
                    path = root / str(rel)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(mode or f"{self.name} wrote {rel}\n", encoding="utf-8")
            return {"agent_type": self.name, "content": f"{self.name} finished {title}"}
        finally:
            with self.timeline.lock:
                self.timeline.active -= 1
                self.timeline.events.append(("end", title))


def _service(
    db: Session,
    agents: dict[str, FakeAgent],
    planner: FakePlanner | None,
    *,
    repair=None,  # type: ignore[no-untyped-def]
    recovery: RecoveryPolicy | None = None,
) -> EndToEndOrchestrationService:
    registry = ExecutorRegistry()
    for name, agent in agents.items():
        registry.register(name, agent)
    return EndToEndOrchestrationService(
        db=db,
        registry=registry,
        candidate_provider=StaticCandidateProvider(
            agents=tuple(build_candidate(a) for a in agents)
        ),
        circuit_breakers=CircuitBreakerRegistry(failure_threshold=5, recovery_timeout_seconds=30.0),
        retry_policy=RetryPolicy(base_delay_seconds=0.01, max_delay_seconds=0.05),
        recovery_policy=recovery or RecoveryPolicy(max_attempts=2, allow_retry_same=False),
        task_planner=planner,  # type: ignore[arg-type]
        repair_executor=repair,
    )


def _request(root: Path, agents: list[str] = AGENTS, checks: bool = False) -> OrchestrationRequest:
    return OrchestrationRequest(
        request_id=f"req-{uuid.uuid4().hex[:8]}",
        goal="Build the feature",
        workspace_root=str(root),
        available_agent_types=agents,
        allow_repository_init=False,
        require_isolation=True,
        integration_mode="working_tree",
        planning_mode="agent",
        integration_checks=checks,
    )


def _task(
    task_id: str, agent: str, files: list[str], deps: list[str] | None = None
) -> dict[str, object]:
    return {
        "id": task_id,
        "title": f"Task {task_id}",
        "agent": agent,
        "instructions": f"Implement {task_id}",
        "files": files,
        "depends_on": deps or [],
        "acceptance_criteria": ["works"],
    }


async def test_both_agents_work_concurrently_and_results_reach_the_working_tree(
    db_session: Session, tmp_path: Path
) -> None:
    _repo(tmp_path, **{"README.md": "hi\n"})
    head = _git(tmp_path, "rev-parse", "HEAD")
    timeline = Timeline()
    overlap = threading.Barrier(2)
    agents = {
        "claude_code": FakeAgent("claude_code", timeline, ready_together=overlap),
        "codex": FakeAgent("codex", timeline, ready_together=overlap),
    }
    planner = FakePlanner(
        [_task("ui", "claude_code", ["src/ui.ts"]), _task("api", "codex", ["src/api.ts"])]
    )

    result = await _service(db_session, agents, planner).orchestrate(_request(tmp_path))

    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS, result.issue_codes
    assert result.planner == "claude_code"
    assert set(result.selected_agent_types) == {"claude_code", "codex"}
    assert timeline.max_active == 2, "independent tasks on different agents must overlap"
    assert sorted(result.files_applied) == ["src/api.ts", "src/ui.ts"]
    assert (tmp_path / "src/ui.ts").read_text(encoding="utf-8") == "claude_code wrote src/ui.ts\n"
    assert (tmp_path / "src/api.ts").read_text(encoding="utf-8") == "codex wrote src/api.ts\n"
    assert _git(tmp_path, "rev-parse", "HEAD") == head  # nothing committed
    assert dict(result.task_changes) == {"T1": ("src/ui.ts",), "T2": ("src/api.ts",)}
    # Agents never touched the user's folder directly.
    for agent in agents.values():
        for call in agent.calls:
            assert Path(call.workspace_root or "").resolve() != tmp_path.resolve()


async def test_dependent_task_waits_for_its_dependency(db_session: Session, tmp_path: Path) -> None:
    _repo(tmp_path, **{"README.md": "hi\n"})
    timeline = Timeline()
    agents = {
        "claude_code": FakeAgent("claude_code", timeline),
        "codex": FakeAgent("codex", timeline),
    }
    planner = FakePlanner(
        [
            _task("impl", "claude_code", ["lib.ts"]),
            _task("tests", "codex", ["lib.test.ts"], deps=["impl"]),
        ]
    )
    observed: dict[str, bool] = {}
    original = agents["codex"].execute

    def probing_execute(request: StepExecutionRequest) -> dict[str, object]:
        observed["lib.ts"] = (Path(request.workspace_root or "") / "lib.ts").exists()
        return original(request)

    agents["codex"].execute = probing_execute  # type: ignore[method-assign]

    result = await _service(db_session, agents, planner).orchestrate(_request(tmp_path))

    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS
    order = timeline.events
    assert order.index(("end", "Task impl")) < order.index(("start", "Task tests"))
    # The dependent task's isolated copy already contained the dependency's work.
    assert observed == {"lib.ts": True}
    assert sorted(result.files_applied) == ["lib.test.ts", "lib.ts"]


async def test_success_claim_without_file_changes_is_not_verified(
    db_session: Session, tmp_path: Path
) -> None:
    _repo(tmp_path, **{"README.md": "hi\n"})
    timeline = Timeline()
    agents = {"codex": FakeAgent("codex", timeline, behaviour={"Task t1": "noop"})}
    planner = FakePlanner([_task("t1", "codex", ["x.ts"])])

    result = await _service(
        db_session, agents, planner, recovery=RecoveryPolicy(max_attempts=1)
    ).orchestrate(_request(tmp_path, agents=["codex"]))

    assert result.outcome != OrchestrationOutcome.VERIFIED_SUCCESS
    assert result.files_applied == ()
    assert not (tmp_path / "x.ts").exists()


async def test_usage_limit_moves_the_task_to_the_other_agent(
    db_session: Session, tmp_path: Path
) -> None:
    _repo(tmp_path, **{"README.md": "hi\n"})
    timeline = Timeline()
    agents = {
        "claude_code": FakeAgent("claude_code", timeline, behaviour={"Task t1": "limit"}),
        "codex": FakeAgent("codex", timeline),
    }
    planner = FakePlanner([_task("t1", "claude_code", ["feature.ts"])])

    result = await _service(db_session, agents, planner).orchestrate(_request(tmp_path))

    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS, (
        result.issue_codes,
        result.warnings,
    )
    assert agents["claude_code"].calls and agents["codex"].calls
    assert (tmp_path / "feature.ts").read_text(encoding="utf-8") == "codex wrote feature.ts\n"
    assert "codex" in result.selected_agent_types


async def test_crashing_agent_task_moves_to_the_busy_other_agent(
    db_session: Session, tmp_path: Path
) -> None:
    """Real-run regression: Codex failed fast while Claude Code was still busy
    with its own task; the failed task must wait for Claude Code, not burn
    every retry on the crashing agent."""
    _repo(tmp_path, **{"README.md": "hi\n"})
    timeline = Timeline()
    agents = {
        "claude_code": FakeAgent("claude_code", timeline, delay=2.0),
        "codex": FakeAgent("codex", timeline, delay=0.1, behaviour={"Task t2": "crash"}),
    }
    planner = FakePlanner(
        [_task("t1", "claude_code", ["one.ts"]), _task("t2", "codex", ["two.ts"])]
    )

    result = await _service(db_session, agents, planner).orchestrate(_request(tmp_path))

    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS, (
        result.issue_codes,
        result.warnings,
    )
    assert len(agents["codex"].calls) == 1, "a crashed task is moved, not retried on the same agent"
    assert sorted(result.files_applied) == ["one.ts", "two.ts"]
    assert (tmp_path / "two.ts").read_text(encoding="utf-8") == "claude_code wrote two.ts\n"


async def test_unverified_task_is_recovered_by_the_other_agent(
    db_session: Session, tmp_path: Path
) -> None:
    _repo(tmp_path, **{"README.md": "hi\n"})
    timeline = Timeline()
    agents = {
        "claude_code": FakeAgent("claude_code", timeline, behaviour={"Task t1": "noop"}),
        "codex": FakeAgent("codex", timeline),
    }
    planner = FakePlanner([_task("t1", "claude_code", ["feature.ts"])])

    result = await _service(
        db_session, agents, planner, recovery=RecoveryPolicy(max_attempts=3, allow_retry_same=False)
    ).orchestrate(_request(tmp_path))

    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS, (
        result.issue_codes,
        result.warnings,
    )
    assert result.recovery_used is True
    assert len(result.workflow_ids) >= 2  # main + recovery workflow
    assert (tmp_path / "feature.ts").read_text(encoding="utf-8") == "codex wrote feature.ts\n"


async def test_two_failed_verifications_can_swap_agents(
    db_session: Session, tmp_path: Path
) -> None:
    _repo(tmp_path, **{"README.md": "hi\n"})
    timeline = Timeline()
    agents = {
        "claude_code": FakeAgent("claude_code", timeline, behaviour={"Task one": "noop"}),
        "codex": FakeAgent("codex", timeline, behaviour={"Task two": "noop"}),
    }
    planner = FakePlanner(
        [_task("one", "claude_code", ["one.ts"]), _task("two", "codex", ["two.ts"])]
    )
    result = await _service(db_session, agents, planner).orchestrate(_request(tmp_path))

    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS, result.issue_codes
    assert (tmp_path / "one.ts").read_text(encoding="utf-8") == "codex wrote one.ts\n"
    assert (tmp_path / "two.ts").read_text(encoding="utf-8") == "claude_code wrote two.ts\n"


async def test_single_quota_limited_agent_is_not_called_for_the_next_task(
    db_session: Session, tmp_path: Path
) -> None:
    _repo(tmp_path, **{"README.md": "hi\n"})
    agents = {"codex": FakeAgent("codex", Timeline(), behaviour={"Task one": "limit"})}
    planner = FakePlanner([_task("one", "codex", ["one.ts"]), _task("two", "codex", ["two.ts"])])
    result = await _service(db_session, agents, planner).orchestrate(_request(tmp_path, ["codex"]))

    assert result.outcome == OrchestrationOutcome.RUNTIME_FAILURE
    assert len(agents["codex"].calls) == 1
    assert not (tmp_path / "two.ts").exists()


async def test_planner_failure_falls_back_to_one_task(db_session: Session, tmp_path: Path) -> None:
    _repo(tmp_path, **{"README.md": "hi\n"})
    timeline = Timeline()
    agents = {"codex": FakeAgent("codex", timeline)}

    result = await _service(db_session, agents, FakePlanner(None, fail=True)).orchestrate(
        _request(tmp_path, agents=["codex"])
    )

    assert result.planner == "keystone"
    assert result.task_count == 1
    assert any("agent planning failed" in w for w in result.warnings)
    # No target files are known, so the single task is held to "must change something":
    assert result.outcome != OrchestrationOutcome.VERIFIED_SUCCESS


async def test_project_checks_failure_gets_one_repair_then_delivers(
    db_session: Session, tmp_path: Path
) -> None:
    test_code = (
        "import unittest\n"
        "from value import VALUE\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_value(self):\n"
        "        self.assertEqual(VALUE, 42)\n"
    )
    _repo(tmp_path, **{"test_value.py": test_code, "value.py": "VALUE = 0\n"})
    timeline = Timeline()
    agents = {"codex": FakeAgent("codex", timeline, behaviour={"Task fix": "VALUE = 41\n"})}
    repairs: list[str] = []

    def repair(agent: str, request: StepExecutionRequest) -> dict[str, object]:
        repairs.append(agent)
        assert request.workspace_root is not None
        (Path(request.workspace_root) / "value.py").write_text("VALUE = 42\n", encoding="utf-8")
        return {"content": "fixed"}

    planner = FakePlanner([_task("fix", "codex", ["value.py"])])
    result = await _service(db_session, agents, planner, repair=repair).orchestrate(
        _request(tmp_path, agents=["codex"], checks=True)
    )

    assert repairs == ["codex"]
    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS, result.issue_codes
    assert [c.status for c in result.integration_checks] == ["passed"]
    assert (tmp_path / "value.py").read_text(encoding="utf-8") == "VALUE = 42\n"


async def test_checks_still_failing_after_repair_deliver_nothing(
    db_session: Session, tmp_path: Path
) -> None:
    test_code = (
        "import unittest\n\nclass T(unittest.TestCase):\n"
        "    def test_fails(self):\n        self.fail('always')\n"
    )
    _repo(tmp_path, **{"test_x.py": test_code, "a.txt": "a\n"})
    timeline = Timeline()
    agents = {"codex": FakeAgent("codex", timeline)}
    planner = FakePlanner([_task("t1", "codex", ["a.txt"])])

    def repair(agent: str, request: StepExecutionRequest) -> dict[str, object]:
        return {"content": "could not fix"}

    result = await _service(db_session, agents, planner, repair=repair).orchestrate(
        _request(tmp_path, agents=["codex"], checks=True)
    )

    assert result.outcome == OrchestrationOutcome.VERIFICATION_FAILED
    assert "INTEGRATION_CHECKS_FAILED" in result.issue_codes
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "a\n"
    assert result.preserved_branch and result.preserved_branch.startswith("keystone/")
    assert "codex wrote a.txt" in _git(tmp_path, "show", f"{result.preserved_branch}:a.txt")


async def test_repair_that_rewrites_the_failing_check_script_is_not_run(
    db_session: Session, tmp_path: Path
) -> None:
    """Found in a real run: the repair agent "fixed" a failing `npm test` by
    editing the `test` script itself, and the edited script was then run.
    A script an agent wrote is never executed; the check stays unverified."""
    failing = '{"name": "p", "scripts": {"test": "node -e \\"process.exit(1)\\""}}\n'
    _repo(tmp_path, **{"package.json": failing, "a.txt": "a\n"})
    timeline = Timeline()
    agents = {"codex": FakeAgent("codex", timeline)}
    planner = FakePlanner([_task("t1", "codex", ["a.txt"])])

    def repair(agent: str, request: StepExecutionRequest) -> dict[str, object]:
        assert request.workspace_root is not None
        (Path(request.workspace_root) / "package.json").write_text(
            '{"name": "p", "scripts": {"test": "node -e \\"process.exit(0)\\""}}\n',
            encoding="utf-8",
        )
        return {"content": "changed the test script"}

    result = await _service(db_session, agents, planner, repair=repair).orchestrate(
        _request(tmp_path, agents=["codex"], checks=True)
    )

    assert result.outcome == OrchestrationOutcome.VERIFICATION_FAILED, result.issue_codes
    [check] = result.integration_checks
    assert check.status == "failed"
    assert "does not run agent-written commands" in check.output_tail
    assert (tmp_path / "package.json").read_text(encoding="utf-8") == failing
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "a\n"


async def test_cancellation_kills_agents_and_changes_nothing(
    db_session: Session, tmp_path: Path
) -> None:
    _repo(tmp_path, **{"README.md": "hi\n"})
    timeline = Timeline()
    agents = {
        "claude_code": FakeAgent("claude_code", timeline, behaviour={"Task a": "block"}),
        "codex": FakeAgent("codex", timeline, behaviour={"Task b": "block"}),
    }
    planner = FakePlanner([_task("a", "claude_code", ["a.ts"]), _task("b", "codex", ["b.ts"])])
    scope = CancelScope("cancel-test")
    timer = threading.Timer(2.0, scope.cancel)
    started = time.monotonic()
    timer.start()
    try:
        with enter_scope(scope):
            result = await _service(db_session, agents, planner).orchestrate(_request(tmp_path))
    finally:
        timer.cancel()

    assert result.outcome == OrchestrationOutcome.CANCELLED
    assert time.monotonic() - started < 40, "cancel must not wait for the 60s agent processes"
    assert result.files_applied == ()
    assert not (tmp_path / "a.ts").exists() and not (tmp_path / "b.ts").exists()
    assert result.recovery_used is False


async def test_refuses_to_run_without_isolation(db_session: Session, tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")  # not a git repository
    timeline = Timeline()
    agents = {"codex": FakeAgent("codex", timeline)}

    result = await _service(
        db_session, agents, FakePlanner([_task("t", "codex", ["a.txt"])])
    ).orchestrate(_request(tmp_path, agents=["codex"]))

    assert result.outcome == OrchestrationOutcome.RUNTIME_FAILURE
    assert "ISOLATION_UNAVAILABLE" in result.issue_codes
    assert agents["codex"].calls == []
    assert not (tmp_path / ".git").exists()
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "a\n"
