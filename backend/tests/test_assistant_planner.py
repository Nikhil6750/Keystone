"""Agent-backed planner: parsing, deterministic validation, read-only
invocation and fallback (no real agent processes are launched)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import pytest

from app.adapters.cancellation import ExecutionCancelledError
from app.adapters.exceptions import AgentProcessError, AgentUsageLimitError
from app.adapters.process_runner import ProcessResult
from app.assistant.planner import (
    AgentPlanningError,
    AgentPlanProposal,
    AgentPlanTask,
    AgentTaskPlanner,
    build_planning_prompt,
    extract_json_object,
    proposal_to_plan,
    single_task_plan,
)
from app.core.config import Settings

BOTH = ["claude_code", "codex"]


def _proposal(*tasks: dict[str, object]) -> AgentPlanProposal:
    return AgentPlanProposal.model_validate({"summary": "s", "tasks": list(tasks)})


def _task(task_id: str, **extra: object) -> dict[str, object]:
    return {"id": task_id, "title": f"Task {task_id}", "instructions": "do it", **extra}


def _plan(proposal: AgentPlanProposal, agents: list[str] = BOTH):  # type: ignore[no-untyped-def]
    return proposal_to_plan(
        proposal,
        goal="Build it",
        available_agents=agents,
        conversation_context="earlier",
        references=["src/a.ts"],
        planner_agent="claude_code",
    )


class TestExtractJson:
    def test_plain_fenced_and_embedded(self) -> None:
        assert extract_json_object('{"a": 1}') == {"a": 1}
        assert extract_json_object('Here:\n```json\n{"a": 2}\n```') == {"a": 2}
        assert extract_json_object('Plan follows {"a": {"b": "}"}} trailing') == {"a": {"b": "}"}}

    def test_no_json_raises(self) -> None:
        with pytest.raises(AgentPlanningError):
            extract_json_object("I could not plan this.")


class TestValidation:
    @pytest.mark.parametrize(
        "bad",
        ["../etc/passwd", "/abs/path", "C:/Windows/x", ".git/config", ".keystone/x", "a\x00b"],
    )
    def test_rejects_unsafe_paths(self, bad: str) -> None:
        with pytest.raises(ValueError):
            AgentPlanTask.model_validate(_task("t1", files=[bad]))

    def test_normalizes_paths(self) -> None:
        task = AgentPlanTask.model_validate(_task("t1", files=["./src\\a.ts", "src/a.ts"]))
        assert task.files == ["src/a.ts"]

    def test_bounds_plan_size(self) -> None:
        with pytest.raises(ValueError):
            _proposal(*[_task(f"t{i}") for i in range(9)])
        with pytest.raises(ValueError):
            AgentPlanProposal.model_validate({"tasks": []})

    def test_unknown_dependency_and_duplicate_ids(self) -> None:
        with pytest.raises(AgentPlanningError):
            _plan(_proposal(_task("t1", depends_on=["t9"])))
        with pytest.raises(AgentPlanningError):
            _plan(_proposal(_task("t1"), _task("t1")))

    def test_cycle_is_rejected(self) -> None:
        with pytest.raises(AgentPlanningError):
            _plan(_proposal(_task("a", depends_on=["b"]), _task("b", depends_on=["a"])))


class TestConversion:
    def test_maps_tasks_dependencies_and_payload(self) -> None:
        plan = _plan(
            _proposal(
                _task(
                    "ui",
                    agent="claude_code",
                    files=["src/App.tsx"],
                    acceptance_criteria=["renders"],
                ),
                _task("tests", kind="test", agent="codex", depends_on=["ui"]),
                _task("rev", kind="review", agent="nobody"),
            )
        )
        keys = [t.key for t in plan.tasks]
        assert keys == ["T1", "T2", "T3"]
        t1, t2, t3 = plan.tasks
        assert t2.depends_on == ["T1"]
        assert t1.input_payload["preferred_agent"] == "claude_code"
        assert t1.input_payload["parallel_safe"] is True
        assert t1.input_payload["target_files_ownership"] == "KNOWN"
        assert t1.input_payload["verification_scope"] == "integration"
        assert t1.input_payload["requires_changes"] is True
        assert t1.input_payload["references"] == ["src/a.ts"]
        assert t1.input_payload["conversation_context"] == "earlier"
        assert t2.input_payload["parallel_safe"] is False  # unknown files never run concurrently
        # An agent outside the eligible pool is dropped; routing decides.
        assert t3.input_payload["preferred_agent"] is None
        assert t3.input_payload["requires_changes"] is False  # reviews need not edit files
        assert plan.metadata["plan_category"] == "agent_planned"

    def test_single_agent_forces_assignment(self) -> None:
        plan = _plan(_proposal(_task("t1", agent="claude_code")), agents=["codex"])
        assert plan.tasks[0].input_payload["preferred_agent"] == "codex"

    def test_single_task_fallback_is_labelled(self) -> None:
        plan = single_task_plan(
            goal="Fix the login bug\nmore detail",
            available_agents=["codex"],
            conversation_context=None,
            references=[],
            reason="planner unavailable",
        )
        assert len(plan.tasks) == 1
        assert plan.tasks[0].name == "Fix the login bug"
        assert plan.metadata["plan_category"] == "single_task_fallback"
        assert plan.tasks[0].input_payload["preferred_agent"] == "codex"


class TestPrompt:
    def test_prompt_contains_rules_and_treats_context_as_data(self) -> None:
        prompt = build_planning_prompt(
            goal="Add dark mode",
            available_agents=BOTH,
            conversation_context="We added a navbar before.",
            references=["src/theme.ts"],
        )
        assert "Add dark mode" in prompt
        assert "src/theme.ts" in prompt
        assert "background data only" in prompt
        assert "small or single-file change is ONE task" in prompt
        assert "use both agents" in prompt

    def test_single_agent_prompt_does_not_demand_both(self) -> None:
        prompt = build_planning_prompt(
            goal="x", available_agents=["codex"], conversation_context=None, references=[]
        )
        assert "use both agents" not in prompt


@dataclass
class ScriptedRunner:
    """Returns per-executable scripted results; records argv and cwd."""

    outputs: dict[str, ProcessResult | Exception]
    calls: list[tuple[str, list[str], str | None]] = field(default_factory=list)

    def run(
        self,
        executable: str,
        arguments: list[str],
        *,
        stdin_text: str | None,
        timeout_seconds: float,
        max_output_characters: int,
        env_overrides: dict[str, str] | None = None,
        cwd: str | None = None,
    ) -> ProcessResult:
        self.calls.append((executable, list(arguments), cwd))
        out = self.outputs[executable]
        if isinstance(out, Exception):
            raise out
        return out


PLAN_JSON = json.dumps(
    {
        "summary": "UI by Claude, tests by Codex",
        "tasks": [
            _task("ui", agent="claude_code", files=["src/App.tsx"]),
            _task("tests", kind="test", agent="codex", files=["src/App.test.tsx"]),
        ],
    }
)


def _claude_ok(text: str) -> ProcessResult:
    return ProcessResult(0, json.dumps({"type": "result", "is_error": False, "result": text}), "")


def _codex_ok(text: str) -> ProcessResult:
    event = {"type": "item.completed", "item": {"type": "agent_message", "text": text}}
    return ProcessResult(0, json.dumps(event) + "\n", "")


def _planner(runner: ScriptedRunner, agents: list[str] = BOTH) -> AgentTaskPlanner:
    executables = {"claude_code": "claude", "codex": "codex"}
    return AgentTaskPlanner(
        Settings(),
        executables={a: executables[a] for a in agents},
        process_runner=runner,
        timeout_seconds=5,
    )


class TestAgentTaskPlanner:
    def test_follow_up_uses_same_model_after_planner_reports_quota(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        runner = ScriptedRunner(
            {"claude": AgentUsageLimitError("usage limit"), "codex": _codex_ok(PLAN_JSON)}
        )
        problems: list[tuple[str, str, str]] = []
        settings = Settings(codex_model="account-model")
        planner = AgentTaskPlanner(
            settings,
            executables={"claude_code": "claude", "codex": "codex"},
            process_runner=runner,
            on_unavailable=lambda *problem: problems.append(problem),
        )
        result = planner.plan(
            goal="Update the file we just created",
            workspace_root=str(tmp_path),
            available_agents=BOTH,
            conversation_context="We implemented src/App.tsx in the earlier turn.",
        )
        assert problems == [("claude_code", "QUOTA_LIMITED", "usage limit")]
        assert result.planner_agent == "codex"
        assert all(t.input_payload["preferred_agent"] == "codex" for t in result.plan.tasks)
        assert all("earlier turn" in str(t.input_payload) for t in result.plan.tasks)
        assert runner.calls[-1][1][-2:] == settings.codex_profile().arguments[-2:]
        assert runner.calls[-1][1][-2:] == ["--model", "account-model"]

    def test_claude_plans_read_only_in_the_workspace(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        runner = ScriptedRunner({"claude": _claude_ok(PLAN_JSON)})
        result = _planner(runner).plan(
            goal="Build", workspace_root=str(tmp_path), available_agents=BOTH
        )
        assert result.planner_agent == "claude_code"
        assert [t.key for t in result.plan.tasks] == ["T1", "T2"]
        executable, argv, cwd = runner.calls[0]
        assert executable == "claude"
        assert cwd == str(tmp_path)
        assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
        assert argv[argv.index("--allowedTools") + 1] == "Read,Glob,Grep,LS"

    def test_falls_back_to_codex_with_read_only_sandbox(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        runner = ScriptedRunner(
            {"claude": _claude_ok("Sorry, no plan."), "codex": _codex_ok(PLAN_JSON)}
        )
        result = _planner(runner).plan(
            goal="Build", workspace_root=str(tmp_path), available_agents=BOTH
        )
        assert result.planner_agent == "codex"
        _, argv, _ = runner.calls[1]
        assert argv[argv.index("--sandbox") + 1] == "read-only"

    def test_all_planners_failing_raises_with_reasons(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        runner = ScriptedRunner(
            {"claude": AgentProcessError("claude exited 1"), "codex": _codex_ok("not json")}
        )
        planner = _planner(runner)
        with pytest.raises(AgentPlanningError) as info:
            planner.plan(goal="Build", workspace_root=str(tmp_path), available_agents=BOTH)
        assert "Claude Code" in str(info.value) and "Codex" in str(info.value)
        assert planner.last_error

    def test_cancellation_is_not_swallowed(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        runner = ScriptedRunner({"claude": ExecutionCancelledError("cancelled")})
        with pytest.raises(ExecutionCancelledError):
            _planner(runner).plan(goal="Build", workspace_root=str(tmp_path), available_agents=BOTH)
        assert len(runner.calls) == 1  # Codex is not tried after a cancel

    def test_only_available_agents_plan(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        runner = ScriptedRunner({"codex": _codex_ok(PLAN_JSON)})
        result = _planner(runner, ["codex"]).plan(
            goal="Build", workspace_root=str(tmp_path), available_agents=["codex"]
        )
        assert result.planner_agent == "codex"
        assert all(t.input_payload["preferred_agent"] == "codex" for t in result.plan.tasks)
