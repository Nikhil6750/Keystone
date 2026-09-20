"""Terminal front-end (`app.cli`) -- proves the CLI is a thin, truthful surface
over the real orchestration stack: the real planner/router/worktree/quality
pipeline runs, the printed progress comes from real events, agent status comes
from the real discovery/availability system, and the exit code and verdict
never claim success the engine did not verify.
"""

import io
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app import cli
from app.adapters.connection import AuthenticationStatus, ConnectionStatus, InstallationStatus
from app.engine.orchestration.events import (
    OrchestrationEvent,
    OrchestrationEventSequence,
    OrchestrationEventType,
)
from app.engine.orchestration.execution import (
    InMemoryOrchestrationExecutionStore,
    OrchestrationExecutionCoordinator,
)
from app.engine.orchestration.models import OrchestrationOutcome, OrchestrationRequest
from app.services.agent_availability import AgentAvailability
from tests.test_orchestration_workspace_evidence import (
    WorkspaceWritingExecutor,
    _request,
    _service,
)
from tests.test_task_worktree_isolation import _init_git_baseline


def _git_repo(path: Path) -> Path:
    _init_git_baseline(path, **{"README.md": "# demo\n"})
    return path


# --- argument handling ------------------------------------------------------


def test_run_command_accepts_a_prompt_and_preferences() -> None:
    args = cli.build_parser().parse_args(
        ["run", "Build a realtime websocket application", "--prefer", "codex,claude"]
    )
    assert args.command == "run"
    assert " ".join(args.prompt) == "Build a realtime websocket application"
    assert cli.normalize_agent_list(args.prefer) == ["codex", "claude_code"]


def test_agents_command_is_registered() -> None:
    assert cli.build_parser().parse_args(["agents"]).command == "agents"


def test_demo_preference_is_configuration_not_engine_code() -> None:
    assert cli.DEFAULT_PREFERRED_AGENTS == ("codex", "claude_code")
    import app.engine.orchestration.service as service_module

    assert not hasattr(service_module, "DEFAULT_PREFERRED_AGENTS")


# --- workspace validation ---------------------------------------------------


def test_current_directory_git_root_becomes_workspace_root(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    root, error = cli.validate_workspace(str(repo))
    assert error is None
    assert root == str(repo.resolve())


def test_non_git_directory_is_refused_and_never_git_initialised(tmp_path: Path) -> None:
    root, error = cli.validate_workspace(str(tmp_path))
    assert root is None
    assert error is not None and "Git repository" in error
    assert not (tmp_path / ".git").exists()


def test_subdirectory_of_a_repo_is_refused(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    (repo / "sub").mkdir()
    root, error = cli.validate_workspace(str(repo / "sub"))
    assert root is None and error is not None and "repository root" in error


def test_run_with_empty_prompt_exits_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    args = SimpleNamespace(prompt=["  "], workspace=None, prefer=None, exclude=None)
    assert cli.cmd_run(args) == cli.EXIT_USAGE  # type: ignore[arg-type]


def test_run_outside_git_exits_usage_error(tmp_path: Path) -> None:
    args = SimpleNamespace(prompt=["x"], workspace=str(tmp_path), prefer=None, exclude=None)
    assert cli.cmd_run(args) == cli.EXIT_USAGE  # type: ignore[arg-type]


# --- truthful agent status --------------------------------------------------


def _availability(**overrides: Any) -> AgentAvailability:
    base: dict[str, Any] = {
        "agent_type": "codex",
        "display_name": "Codex",
        "enabled": True,
        "available": True,
        "registered": True,
        "execution_mode": "local_cli",
        "reason": "",
        "installation_status": InstallationStatus.INSTALLED,
        "authentication_status": AuthenticationStatus.AUTHENTICATED,
        "connection_status": ConnectionStatus.CONNECTED,
        "version": None,
        "last_checked_at": None,
    }
    base.update(overrides)
    return AgentAvailability(**base)


def test_agent_status_strings_reflect_real_availability() -> None:
    assert cli.describe_availability(_availability()) == "Connected"
    assert (
        cli.describe_availability(
            _availability(installation_status=InstallationStatus.NOT_INSTALLED)
        )
        == "Not installed"
    )
    assert (
        cli.describe_availability(
            _availability(authentication_status=AuthenticationStatus.UNAUTHENTICATED)
        )
        == "Sign-in required"
    )
    unavailable = cli.describe_availability(
        _availability(agent_type="antigravity", execution_supported=False, registered=False)
    )
    assert unavailable.startswith("Runtime unavailable")


def test_unusable_agents_are_never_routable() -> None:
    assert cli.is_usable(_availability())
    assert not cli.is_usable(_availability(execution_supported=False))
    assert not cli.is_usable(_availability(registered=False))
    assert not cli.is_usable(
        _availability(authentication_status=AuthenticationStatus.UNAUTHENTICATED)
    )


def test_agents_command_reuses_real_discovery(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "prepare_environment", lambda: None)
    monkeypatch.setattr(cli, "activate_installed_agents", lambda registry, settings: {})
    code = cli.cmd_agents(SimpleNamespace(verify=False))  # type: ignore[arg-type]
    printed = capsys.readouterr().out
    assert code == cli.EXIT_OK
    for name in ("Claude Code", "Codex", "Antigravity", "Gemini"):
        assert name in printed


# --- verdict gating ---------------------------------------------------------


def _event(kind: OrchestrationEventType, seq: int, **fields: Any) -> OrchestrationEvent:
    return OrchestrationEvent(
        event_id=f"e{seq}",
        execution_id="x",
        sequence=seq,
        event_type=kind,
        timestamp=datetime.now(UTC),
        **fields,
    )


def _record(outcome: OrchestrationOutcome) -> Any:
    result = SimpleNamespace(
        outcome=outcome,
        selected_agent_types=("codex",),
        attempt_count=1,
        recovery_used=False,
        quality_verdict_status=None,
        verification_status=None,
        warnings=(),
        issue_codes=(),
    )
    return SimpleNamespace(result=result, error_summary=None)


def _renderer() -> tuple[cli.Renderer, io.StringIO]:
    buf = io.StringIO()
    return cli.Renderer(out=buf, verbose=True), buf


def test_verified_success_exits_zero() -> None:
    renderer, buf = _renderer()
    code = cli._report(_record(OrchestrationOutcome.VERIFIED_SUCCESS), renderer, renderer.say)
    assert code == cli.EXIT_OK
    assert "VERIFIED_SUCCESS" in buf.getvalue()


@pytest.mark.parametrize(
    "outcome",
    [o for o in OrchestrationOutcome if o is not OrchestrationOutcome.VERIFIED_SUCCESS],
)
def test_every_non_success_outcome_exits_non_zero(outcome: OrchestrationOutcome) -> None:
    renderer, buf = _renderer()
    code = cli._report(_record(outcome), renderer, renderer.say)
    assert code == cli.EXIT_FAILED
    assert "VERIFIED_SUCCESS" not in buf.getvalue()


def test_failed_execution_without_result_exits_non_zero() -> None:
    renderer, buf = _renderer()
    record = SimpleNamespace(result=None, error_summary="boom")
    assert cli._report(record, renderer, renderer.say) == cli.EXIT_FAILED
    assert "VERIFIED_SUCCESS" not in buf.getvalue()


def test_verified_outcome_with_failed_task_is_not_reported_as_success() -> None:
    renderer, buf = _renderer()
    renderer.handle(_event(OrchestrationEventType.STEP_FAILED, 1, task_key="T1", agent_id="codex"))
    code = cli._report(_record(OrchestrationOutcome.VERIFIED_SUCCESS), renderer, renderer.say)
    assert code == cli.EXIT_FAILED
    assert "VERIFIED_SUCCESS" not in buf.getvalue()


def test_retried_task_that_finally_succeeds_is_success() -> None:
    renderer, _ = _renderer()
    renderer.handle(_event(OrchestrationEventType.STEP_FAILED, 1, task_key="T1"))
    renderer.handle(_event(OrchestrationEventType.STEP_COMPLETED, 2, task_key="T1"))
    assert cli._report(_record(OrchestrationOutcome.VERIFIED_SUCCESS), renderer, renderer.say) == (
        cli.EXIT_OK
    )


def test_final_merge_conflict_is_not_reported_as_success() -> None:
    renderer, buf = _renderer()
    renderer.handle(
        _event(
            OrchestrationEventType.INTEGRATION_CONFLICT,
            1,
            status="conflict",
            safe_issue_codes=("a.py",),
        )
    )
    code = cli._report(_record(OrchestrationOutcome.VERIFIED_SUCCESS), renderer, renderer.say)
    assert code == cli.EXIT_FAILED
    assert "INTEGRATION_CONFLICT" in buf.getvalue()


def test_isolated_success_without_final_merge_is_not_reported_as_success() -> None:
    renderer, buf = _renderer()
    renderer.handle(
        _event(OrchestrationEventType.WORKSPACE_CREATED, 1, task_key="T1", status="created")
    )
    code = cli._report(_record(OrchestrationOutcome.VERIFIED_SUCCESS), renderer, renderer.say)
    assert code == cli.EXIT_FAILED
    assert "INTEGRATION_INCOMPLETE" in buf.getvalue()


def test_renderer_prints_only_what_events_say() -> None:
    renderer, buf = _renderer()
    renderer.handle(_event(OrchestrationEventType.STEP_STARTED, 1, task_key="T1", agent_id="codex"))
    renderer.handle(_event(OrchestrationEventType.STEP_STARTED, 1, task_key="T1", agent_id="codex"))
    text = buf.getvalue()
    assert text.count("[RUN]     T1") == 1  # dedup by sequence
    assert "T2" not in text


# --- end to end through the real orchestration pipeline ---------------------


async def test_cli_drives_real_orchestration_into_the_canonical_workspace(
    db_session: Session, tmp_path: Path
) -> None:
    repo = _git_repo(tmp_path)
    workspace_root, error = cli.validate_workspace(str(repo))
    assert error is None and workspace_root is not None

    executor = WorkspaceWritingExecutor(passing=True)
    store = InMemoryOrchestrationExecutionStore()

    def factory(
        request: OrchestrationRequest, sink: Any, sequence: OrchestrationEventSequence
    ) -> tuple[Any, Any]:
        service = _service(
            db_session,
            executor=executor,
            enable_worktree_isolation=True,
            event_sink=sink,
            event_sequence=sequence,
        )
        return service, lambda: None

    coordinator = OrchestrationExecutionCoordinator(
        store=store, service_factory=factory, require_workspace=True
    )
    request = _request(workspace_root)
    buf = io.StringIO()
    renderer = cli.Renderer(
        out=buf, verbose=True, plan_loader=lambda wf: ["[1] planned-by-real-planner"]
    )

    code = await cli.execute_and_render(store, coordinator, request, renderer)

    text = buf.getvalue()
    assert code == cli.EXIT_OK
    assert "VERIFIED_SUCCESS" in text
    # planner + routing + workflow + worktree + integration all really ran
    assert "Planning..." in text
    assert "Plan:" in text and "planned-by-real-planner" in text
    assert "worktree ready for" in text
    assert "Integrated into your workspace." in text
    assert executor.calls, "the real executor was invoked"
    # each task ran in an isolated worktree, never directly in the canonical repo
    assert all(
        call.workspace_root != workspace_root and ".keystone" in str(call.workspace_root)
        for call in executor.calls
    )
    # final code landed in the user's original workspace
    assert (repo / "add.js").exists() and (repo / "add.test.js").exists()
    status = subprocess.run(
        ["git", "log", "--oneline"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout
    assert "integrate execution" in status


async def test_cli_failed_orchestration_exits_non_zero_and_leaves_workspace_clean(
    db_session: Session, tmp_path: Path
) -> None:
    from app.engine.verification.recovery import RecoveryPolicy

    repo = _git_repo(tmp_path)
    executor = WorkspaceWritingExecutor(passing=False)
    store = InMemoryOrchestrationExecutionStore()

    def factory(
        request: OrchestrationRequest, sink: Any, sequence: OrchestrationEventSequence
    ) -> tuple[Any, Any]:
        service = _service(
            db_session,
            executor=executor,
            enable_worktree_isolation=True,
            event_sink=sink,
            event_sequence=sequence,
            recovery_policy=RecoveryPolicy(
                max_attempts=1, allow_reroute=False, allow_retry_same=False
            ),
        )
        return service, lambda: None

    coordinator = OrchestrationExecutionCoordinator(
        store=store, service_factory=factory, require_workspace=True
    )
    buf = io.StringIO()
    code = await cli.execute_and_render(
        store, coordinator, _request(str(repo.resolve())), cli.Renderer(out=buf, verbose=True)
    )

    assert code == cli.EXIT_FAILED
    assert "VERIFIED_SUCCESS" not in buf.getvalue()
    assert not (repo / "add.js").exists(), "failed work must never reach the canonical workspace"


def test_prepare_environment_gives_real_tasks_a_realistic_timeout(monkeypatch, tmp_path) -> None:
    import os

    monkeypatch.setattr(os, "environ", os.environ.copy())
    for key in ("KEYSTONE_AGENT_DEFAULT_TIMEOUT_SECONDS", "KEYSTONE_DATABASE_URL", "DATABASE_URL"):
        os.environ.pop(key, None)
    monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)
    cli.prepare_environment()
    assert os.environ["KEYSTONE_AGENT_DEFAULT_TIMEOUT_SECONDS"] == "900"
    assert "keystone.db" in os.environ["KEYSTONE_DATABASE_URL"]
