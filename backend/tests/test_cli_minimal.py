"""The default (non-verbose) terminal view: short, truthful, no architecture
noise -- while failures always carry enough to act on."""

import io
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app import cli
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
from app.services.agent_team import ModelInfo, resolve_selection, resolve_team
from tests.test_cli import _git_repo
from tests.test_orchestration_workspace_evidence import (
    WorkspaceWritingExecutor,
    _request,
    _service,
)

T = OrchestrationEventType


def _ev(kind: OrchestrationEventType, seq: int, **fields: Any) -> OrchestrationEvent:
    return OrchestrationEvent(
        event_id=f"e{seq}",
        execution_id="x",
        sequence=seq,
        event_type=kind,
        timestamp=datetime.now(UTC),
        **fields,
    )


def _renderer(**kw: Any) -> tuple[cli.Renderer, io.StringIO]:
    buf = io.StringIO()
    r = cli.Renderer(out=buf, titles={"T1": "Create hello.py", "T2": "Add a test"}, **kw)
    return r, buf


def _feed(r: cli.Renderer, *events: OrchestrationEvent) -> None:
    for event in events:
        r.handle(event)


_HAPPY = [
    (T.EXECUTION_STARTED, {}),
    (T.PLANNING_COMPLETED, {"message": "task_count=2"}),
    (T.WORKFLOW_CREATED, {"workflow_id": "wf"}),
    (T.WORKFLOW_STARTED, {}),
    (T.STEP_STARTED, {"task_key": "T1", "agent_id": "openrouter", "attempt_number": 1}),
    (T.TASK_WAITING, {"task_key": "T2", "reason_category": "dependency"}),
    (T.TASK_WAITING, {"task_key": "T2", "reason_category": "agent_busy"}),
    (T.STEP_COMPLETED, {"task_key": "T1", "agent_id": "openrouter"}),
    (T.STEP_STARTED, {"task_key": "T2", "agent_id": "openrouter", "attempt_number": 1}),
    (T.STEP_COMPLETED, {"task_key": "T2", "agent_id": "openrouter"}),
    (T.VERIFICATION_STARTED, {}),
    (T.VERIFICATION_COMPLETED, {"verification_status": "passed"}),
    (
        T.WORKSPACE_CREATED,
        {"task_key": "T1", "status": "created", "relative_path": ".keystone/wt/T1"},
    ),
    (T.INTEGRATION_STARTED, {"task_key": "T1", "message": "integrating 2 file(s)"}),
    (T.INTEGRATION_COMPLETED, {"task_key": "T1", "status": "integrated"}),
    (T.INTEGRATION_STARTED, {"task_key": "T2"}),
    (T.INTEGRATION_COMPLETED, {"status": "merged", "message": "final result merged"}),
]


def _run_happy(r: cli.Renderer) -> None:
    _feed(r, *[_ev(kind, i + 1, **f) for i, (kind, f) in enumerate(_HAPPY)])


def test_default_view_is_short_and_free_of_internal_noise():
    r, buf = _renderer()
    _run_happy(r)
    text = buf.getvalue()

    for expected in (
        "Planning...",
        "✓ 2 tasks",
        "● Create hello.py",
        "✓ Create hello.py",
        "● Add a test",
        "Verifying...",
        "✓ Verified",
        "Integrating...",
        "✓ Integrated",
    ):
        assert expected in text, expected
    # internal detail stays out of the default view
    for hidden in (
        ".keystone",
        "worktree",
        "Model:",
        "Attempt",
        "[WAIT]",
        "Agent:",
        "waiting",
        "Provider",
        "T1",
        "routing",
        "manager",
    ):
        assert hidden not in text, hidden
    assert text.count("Integrating...") == 1  # not repeated per task
    assert len(text.splitlines()) <= 14


def test_verbose_view_keeps_the_technical_detail():
    r, buf = _renderer(verbose=True)
    _run_happy(r)
    text = buf.getvalue()
    assert "worktree ready for T1: .keystone/wt/T1" in text
    assert "Model:" in text and "Attempt: 1" in text and "[WAIT]" in text
    assert "Agent: OpenRouter" in text


def test_multi_agent_view_shows_who_does_what():
    r, buf = _renderer(multi_agent=True)
    r.assignments.update({"T1": "claude_code", "T2": "openrouter"})
    _feed(
        r,
        _ev(T.WORKFLOW_CREATED, 1, workflow_id="wf"),
        _ev(T.STEP_STARTED, 2, task_key="T1", agent_id="claude_code", attempt_number=1),
        _ev(T.STEP_COMPLETED, 3, task_key="T2", agent_id="openrouter"),
    )
    lines = buf.getvalue().splitlines()
    assert any(re.match(r"○ Create hello\.py\s+Claude\s+Waiting", ln) for ln in lines)
    assert any(re.match(r"○ Add a test\s+OpenRouter\s+Waiting", ln) for ln in lines)
    assert any(re.match(r"● Create hello\.py\s+Claude\s+Working", ln) for ln in lines)
    assert any(re.match(r"✓ Add a test\s+OpenRouter\s+Done", ln) for ln in lines)


# --- failures always carry an actionable reason ----------


def test_failures_skips_reroutes_and_limits_are_shown_without_verbose():
    r, buf = _renderer()
    _feed(
        r,
        _ev(
            T.STEP_FAILED,
            1,
            task_key="T1",
            agent_id="openrouter",
            status="failed",
            message="OpenRouter rate limit reached (HTTP 429)",
        ),
        _ev(T.AGENT_HEALTH_CHANGED, 2, agent_id="openrouter", status="QUOTA_LIMITED"),
        _ev(T.AGENT_HEALTH_CHANGED, 3, agent_id="claude_code", status="DEGRADED"),
        _ev(
            T.TASK_REROUTED,
            4,
            task_key="T1",
            previous_agent_id="openrouter",
            new_agent_id="claude_code",
        ),
        _ev(
            T.STEP_FAILED,
            5,
            task_key="T2",
            agent_id="claude_code",
            status="skipped",
            message="not run: required task failed (T1)",
        ),
        _ev(T.VERIFICATION_COMPLETED, 6, verification_status="failed", message="tests failed"),
        _ev(T.INTEGRATION_CONFLICT, 7, safe_issue_codes=("a.py",), status="conflict"),
        _ev(T.EXECUTION_FAILED, 8, status="ManagerError"),
    )
    text = buf.getvalue()
    assert "✗ Create hello.py [OpenRouter] - OpenRouter rate limit reached (HTTP 429)" in text
    assert "! OpenRouter: usage/credit limit reached" in text
    assert "DEGRADED" not in text  # internal health state, shown only in verbose
    assert "↻ Create hello.py: OpenRouter -> Claude" in text
    assert "○ Add a test - not run (not run: required task failed (T1))" in text
    assert "✗ Verification: failed" in text and "tests failed" in text
    assert "Integration conflict with your workspace (left untouched): a.py" in text
    assert "Execution error: ManagerError" in text


def test_a_failed_openrouter_plan_is_always_disclosed_even_in_the_default_view():
    r, buf = _renderer(planner_name="OpenRouter · vendor/m")
    _feed(
        r,
        _ev(T.MANAGER_COMPLETED, 1, status="True"),
        _ev(
            T.MANAGER_FALLBACK,
            2,
            message="manager model failed (ManagerUnavailableError: HTTP 401)",
        ),
        _ev(T.PLANNING_COMPLETED, 3, message="task_count=3"),
    )
    text = buf.getvalue()
    assert "did not plan: manager model failed (ManagerUnavailableError: HTTP 401)" in text
    assert "Planned by" not in text and "built-in planner" in text


def test_a_real_openrouter_plan_is_reported_only_without_a_fallback():
    r, buf = _renderer(planner_name="OpenRouter · vendor/m")
    _feed(
        r,
        _ev(T.MANAGER_COMPLETED, 1, status="True"),
        _ev(T.PLANNING_COMPLETED, 2, message="task_count=3"),
    )
    assert "✓ Planned by OpenRouter · vendor/m" in buf.getvalue()


def test_without_a_requested_manager_the_fallback_is_silent():
    r, buf = _renderer()
    _feed(r, _ev(T.MANAGER_FALLBACK, 1, message="no manager model configured"))
    assert buf.getvalue() == ""


# --- observable activity only ----------


@pytest.mark.parametrize(
    ("tool", "arg", "expected"),
    [
        ("write_file", "hello.py", "Editing hello.py"),
        ("read_file", "src/a.py", "Reading src/a.py"),
        ("list_files", "", "Reading files"),
        ("search_files", "TODO", "Searching files"),
        ("run_tests", "", "Running tests"),
        ("git_diff", "", "Checking git diff"),
        ("run_command", "pytest -q", "Running pytest"),
        ("run_command", "python -m unittest discover -v", "Running unittest"),
        ("run_command", "node app.js", "Running node"),
    ],
)
def test_tool_calls_are_described_in_plain_words(tool, arg, expected):
    assert cli.describe_tool(tool, arg) == expected


def test_tool_activity_shows_real_calls_once_and_never_raw_json():
    r, buf = _renderer()
    r.tool_activity("T1", "list_files", "list_files")
    r.tool_activity("T1", "write_file", "write_file hello.py")
    r.tool_activity("T1", "write_file", "write_file hello.py")  # immediate repeat is collapsed
    r.tool_activity("T1", "run_tests", "run_tests")
    lines = [ln.strip() for ln in buf.getvalue().splitlines()]
    assert lines == ["Reading files", "Editing hello.py", "Running tests"]
    assert "{" not in buf.getvalue() and "Tool:" not in buf.getvalue()


def test_verbose_tool_activity_shows_the_technical_call():
    r, buf = _renderer(verbose=True)
    r.tool_activity("T1", "write_file", "write_file hello.py")
    assert "[T1] Tool: write_file hello.py" in buf.getvalue()


def test_file_activity_hides_internal_paths_and_caps_the_noise():
    r, buf = _renderer()
    paths = ["a.py", "__pycache__/a.pyc", ".keystone/evidence/x.json", ".git/index"] + [
        f"f{i}.py" for i in range(10)
    ]
    for i, path in enumerate(paths):
        r.handle(
            _ev(T.FILE_ACTIVITY, i + 1, task_key="T1", relative_path=path, activity="modified")
        )
    shown = [ln.strip() for ln in buf.getvalue().splitlines()]
    assert shown[0] == "Editing a.py"
    assert len(shown) == 6 and not any(
        "pycache" in s or ".keystone" in s or ".git" in s for s in shown
    )


def test_no_invented_states_are_ever_printed():
    r, buf = _renderer()
    _run_happy(r)
    r.tool_activity("T1", "run_tests", "run_tests")
    lowered = buf.getvalue().lower()
    for invented in ("thinking", "reasoning", "almost done", "analyzing", "pondering"):
        assert invented not in lowered


def test_heartbeat_is_a_plain_elapsed_time_and_rate_limited():
    now = [100.0]
    r, buf = _renderer(clock=lambda: now[0])
    r.handle(_ev(T.EXECUTION_HEARTBEAT, 1, task_key="T1", elapsed_seconds=12.0))
    now[0] = 110.0
    r.handle(_ev(T.EXECUTION_HEARTBEAT, 2, task_key="T1", elapsed_seconds=22.0))
    now[0] = 140.0
    r.handle(_ev(T.EXECUTION_HEARTBEAT, 3, task_key="T1", elapsed_seconds=52.0))
    lines = [ln.strip() for ln in buf.getvalue().splitlines()]
    assert lines == ["Working... 12s", "Working... 52s"]


# --- header and verdict ----------


def _resolution(mode: str, agents: str | None, readiness: dict[str, tuple[bool, str]], models=None):
    return resolve_team(
        resolve_selection(mode=mode, agents=agents, excluded=[]), readiness, models or {}
    )


def test_single_agent_header_names_the_agent_and_model_and_the_goal():
    res = _resolution(
        "locked",
        "openrouter",
        {"openrouter": (True, "Ready")},
        {"openrouter": ModelInfo("vendor/m", "invocation_argument")},
    )
    buf = io.StringIO()
    cli.render_header(res, "Create hello.py and test it", buf)
    text = buf.getvalue()
    assert "KEYSTONE" in text and "Using: OpenRouter · vendor/m" in text
    assert "Mode: Locked" in text and "> Create hello.py and test it" in text
    assert "Provider" not in text and "Effective" not in text and "----" not in text


def test_team_header_and_skipped_agents_are_reported():
    res = _resolution(
        "preferred",
        "claude,openrouter,antigravity",
        {
            "claude_code": (True, "Ready"),
            "openrouter": (True, "Ready"),
            "antigravity": (False, "Not headless-ready"),
        },
    )
    buf = io.StringIO()
    cli.render_header(res, "goal", buf)
    text = buf.getvalue()
    assert "Team: Claude + OpenRouter" in text and "Mode: Preferred" in text
    assert "! Antigravity skipped: Not headless-ready" in text
    assert "Codex" not in text  # not selected: never mentioned


def _record(outcome: OrchestrationOutcome, **kw: Any) -> Any:
    result = SimpleNamespace(
        outcome=outcome,
        selected_agent_types=("openrouter",),
        attempt_count=1,
        recovery_used=False,
        quality_verdict_status="ACCEPTED",
        verification_status=None,
        warnings=kw.get("warnings", ()),
        issue_codes=kw.get("issue_codes", ()),
    )
    return SimpleNamespace(result=result, error_summary=None)


def test_success_verdict_hides_routine_warnings_but_verbose_shows_them():
    warnings = ("no manager model configured; using deterministic fallback",)
    for verbose, expect_warning in ((False, False), (True, True)):
        r, buf = _renderer(verbose=verbose)
        cli._report(_record(OrchestrationOutcome.VERIFIED_SUCCESS, warnings=warnings), r, r.say)
        text = buf.getvalue()
        assert text.strip().endswith("VERIFIED_SUCCESS")
        assert ("deterministic fallback" in text) is expect_warning
        assert ("Attempts:" in text) is verbose and ("Agents used" in text) is verbose


def test_failure_verdict_keeps_actionable_warnings_in_the_default_view():
    warnings = ("verification covered only completed tasks; unresolved required tasks: T1, T3",)
    r, buf = _renderer()
    code = cli._report(
        _record(
            OrchestrationOutcome.RUNTIME_FAILURE,
            warnings=warnings,
            issue_codes=("REQUIRED_TASKS_UNRESOLVED",),
        ),
        r,
        r.say,
    )
    text = buf.getvalue()
    assert code == cli.EXIT_FAILED and "unresolved required tasks: T1, T3" in text
    assert text.strip().endswith("RUNTIME_FAILURE") and "REQUIRED_TASKS_UNRESOLVED" not in text


def test_verdict_gates_still_apply_in_the_default_view():
    r, buf = _renderer()
    r.handle(
        _ev(T.STEP_FAILED, 1, task_key="T1", agent_id="openrouter", status="failed", message="x")
    )
    code = cli._report(_record(OrchestrationOutcome.VERIFIED_SUCCESS), r, r.say)
    assert code == cli.EXIT_FAILED and "VERIFIED_SUCCESS" not in buf.getvalue()
    assert "STEP_FAILURES" in buf.getvalue()


def test_verbose_flag_is_parsed():
    parser = cli.build_parser()
    assert parser.parse_args(["run", "goal"]).verbose is False
    assert parser.parse_args(["run", "goal", "--verbose"]).verbose is True


# --- through the real pipeline ----------


async def test_default_view_through_the_real_pipeline(db_session: Session, tmp_path: Path):
    repo = _git_repo(tmp_path)
    store = InMemoryOrchestrationExecutionStore()
    executor = WorkspaceWritingExecutor(passing=True)

    def factory(request: OrchestrationRequest, sink: Any, sequence: OrchestrationEventSequence):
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
    buf = io.StringIO()
    renderer = cli.Renderer(out=buf)
    code = await cli.execute_and_render(store, coordinator, _request(str(repo.resolve())), renderer)

    text = buf.getvalue()
    assert code == cli.EXIT_OK and text.strip().endswith("VERIFIED_SUCCESS")
    for expected in ("Planning...", "Verifying...", "✓ Verified", "✓ Integrated"):
        assert expected in text
    assert ".keystone" not in text and "worktree" not in text and "Attempts" not in text
    assert (repo / "add.js").exists()
