"""Regressions for goal propagation, production verification, and acceptance."""

import subprocess
from pathlib import Path

import pytest

from app.contracts.planning import PlanningRequest
from app.engine.orchestration.compiler import compile_workflow_create
from app.engine.orchestration.models import OrchestrationOutcome
from app.engine.orchestration.worktree import TaskWorkspaceCoordinator
from app.engine.planning.planner import Planner
from app.engine.quality.coordinator import QualityFactoryCoordinator
from app.engine.verification.recovery import RecoveryPolicy
from tests.support.orchestration_fakes import RICH_SUCCESS_OUTPUT
from tests.test_orchestration_workspace_evidence import (
    WorkspaceWritingExecutor,
    _request,
    _service,
)


@pytest.mark.parametrize(
    "goal,target",
    [
        ("Create scripts/Report.py that lists duplicate invoice numbers", "scripts/Report.py"),
        ("Update lib/format.js to preserve trailing whitespace", "lib/format.js"),
        ("Create a utility that groups photographs by capture date", None),
    ],
)
def test_fallback_preserves_goal_in_every_executable_task(goal, target):
    plan = Planner().plan(PlanningRequest(goal=goal))
    compiled = compile_workflow_create(plan, {task.key: "demo" for task in plan.tasks})
    assert compiled.input_payload["goal"] == goal
    for task in plan.tasks:
        assert goal in task.input_payload["objective"]
        assert task.expected_outcome is not None
    if target:
        assert target in plan.tasks[0].input_payload["target_files"]
    if target and target.endswith(".py"):
        assert plan.tasks[0].task_type != "backend_development"
        assert plan.tasks[0].name == goal


class PythonArtifactExecutor:
    def __init__(self, mode="passing", canonical=None):
        self.mode = mode
        self.canonical = canonical
        self.calls = []

    def execute(self, request):
        self.calls.append(request)
        root = Path(request.workspace_root)
        assert root != self.canonical
        if len(self.calls) == 1:
            (root / "answer.py").write_text("def answer():\n    return 42\n")
            if self.mode != "missing_tests":
                expected = 0 if self.mode == "failing_test" else 42
                (root / "test_answer.py").write_text(
                    "import unittest\nfrom answer import answer\n"
                    "class AnswerTest(unittest.TestCase):\n"
                    f"    def test_answer(self):\n        self.assertEqual(answer(), {expected})\n"
                )
        else:
            # Dependency artifacts must arrive through the integration candidate.
            assert (root / "answer.py").is_file()
            assert (root / "test_answer.py").is_file()
        if self.canonical is not None and len(self.calls) == 3:
            (self.canonical / "answer.py").write_text("user's concurrent edit\n")
        return {"content": "Completed successfully", "metadata": {"execution_mode": "local_cli"}}


def _no_recovery():
    return RecoveryPolicy(max_attempts=1, allow_reroute=False, allow_retry_same=False)


async def test_real_quality_checks_and_isolated_dependencies_pass(db_session, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    executor = PythonArtifactExecutor()
    quality = QualityFactoryCoordinator()
    service = _service(
        db_session,
        executor=executor,
        enable_worktree_isolation=True,
        quality_coordinator=quality,
        recovery_policy=_no_recovery(),
    )
    result = await service.orchestrate(_request(str(root), goal="Create answer.py returning 42"))
    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS
    assert not result.recovery_used
    assert len(executor.calls) == result.task_count
    assert all(Path(call.workspace_root) != root for call in executor.calls)
    assert all(run.verdict.passed for run in service._quality_runs_by_task_key.values())
    assert (root / "answer.py").exists()
    assert (root / "test_answer.py").exists()
    tracked = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "answer.py"], cwd=root, capture_output=True
    )
    assert tracked.returncode == 0


async def test_node_quality_runner_matches_workspace_evidence(db_session, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    service = _service(
        db_session,
        executor=WorkspaceWritingExecutor(passing=True),
        enable_worktree_isolation=True,
        quality_coordinator=QualityFactoryCoordinator(),
        recovery_policy=_no_recovery(),
    )
    result = await service.orchestrate(_request(str(root)))
    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS
    assert not result.recovery_used
    assert (root / "add.js").exists()


@pytest.mark.parametrize("mode", ["failing_test", "missing_tests"])
async def test_bad_or_missing_evidence_still_blocks_integration(db_session, tmp_path, mode):
    root = tmp_path / "repo"
    root.mkdir()
    service = _service(
        db_session,
        executor=PythonArtifactExecutor(mode),
        enable_worktree_isolation=True,
        quality_coordinator=QualityFactoryCoordinator(),
        recovery_policy=_no_recovery(),
    )
    result = await service.orchestrate(_request(str(root), goal="Create answer.py returning 42"))
    assert result.outcome != OrchestrationOutcome.VERIFIED_SUCCESS
    assert not (root / "answer.py").exists()


@pytest.mark.parametrize("failed_position", [2, 3])
async def test_partial_passed_verification_cannot_hide_failed_tasks(
    db_session, tmp_path, failed_position
):
    class FailsAfterPassingEvidence:
        def __init__(self):
            self.calls = []

        def execute(self, request):
            self.calls.append(request)
            if request.step_name.startswith("Test:" if failed_position == 2 else "Verify:"):
                raise RuntimeError("required task failed")
            return dict(RICH_SUCCESS_OUTPUT)

    service = _service(
        db_session, executor=FailsAfterPassingEvidence(), recovery_policy=_no_recovery()
    )
    result = await service.orchestrate(
        _request(str(tmp_path), goal="Create answer.py returning 42")
    )
    # The aggregate only covered the tasks that completed: it must not be
    # reported as an overall "passed" while a required task is unresolved.
    assert result.verification_status.value != "passed"
    assert "REQUIRED_TASKS_UNRESOLVED" in result.issue_codes
    assert result.outcome != OrchestrationOutcome.VERIFIED_SUCCESS


async def test_final_canonical_merge_failure_prevents_success(db_session, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    service = _service(
        db_session,
        executor=PythonArtifactExecutor(canonical=root),
        enable_worktree_isolation=True,
        quality_coordinator=QualityFactoryCoordinator(),
        recovery_policy=_no_recovery(),
    )
    result = await service.orchestrate(_request(str(root), goal="Create answer.py returning 42"))
    assert result.verification_status.value == "passed"
    assert result.outcome == OrchestrationOutcome.RUNTIME_FAILURE
    assert "FINAL_INTEGRATION_FAILED" in result.issue_codes
    assert (root / "answer.py").read_text() == "user's concurrent edit\n"


def test_failed_task_commit_is_not_reported_as_integrated(tmp_path):
    coordinator = TaskWorkspaceCoordinator(str(tmp_path), "commit-failure")
    root = Path(coordinator.workspace_for("task"))
    (root / "answer.py").write_text("answer = 42\n")
    hook = tmp_path / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    try:
        assert coordinator.integrate("task").status == "error"
    finally:
        coordinator.finalize(succeeded=False)
    assert not (tmp_path / "answer.py").exists()
