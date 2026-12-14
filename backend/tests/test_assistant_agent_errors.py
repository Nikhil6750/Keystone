"""Real-run failure surfacing for the VS Code assistant path.

Found in a real end-to-end run: `codex exec --json` exited non-zero with only
"Reading prompt from stdin..." on stderr, while the reason (a `model` in the
user's ~/.codex/config.toml that their account may not use) was in the JSONL
on stdout. KeyStone retried it three times and never moved the task to Claude
Code, because (a) the error was an opaque process error and (b) the router saw
every alternative as status UNKNOWN. These tests pin all three repairs.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.adapters.codex import CodexAdapter, codex_error_messages
from app.adapters.exceptions import (
    AgentAuthenticationError,
    AgentOutputError,
    AgentProcessError,
    AgentUnavailableError,
    AgentUsageLimitError,
)
from app.adapters.prompt_builder import PromptBuilder
from app.adapters.types import create_cli_profile
from app.assistant.agents import AgentStatus as AssistantAgentStatus
from app.assistant.agents import AgentStatusService
from app.contracts.enums import AgentStatus
from app.engine.executor import StepExecutionRequest
from app.engine.orchestration.health import health_for_error
from app.engine.orchestration.runtime import RegistryCandidateProvider
from app.engine.registry import ExecutorRegistry
from tests.support.executors import RecordingExecutor
from tests.support.fakes import FakeProcessRunner

# Shape captured from codex-cli 0.155.1 (account details removed).
_MODEL_ERROR = json.dumps(
    {
        "type": "error",
        "message": json.dumps(
            {
                "type": "error",
                "status": 400,
                "error": {
                    "type": "invalid_request_error",
                    "message": "The 'gpt-x-test' model is not supported when using "
                    "Codex with a ChatGPT account.",
                    "code": "model_not_found",
                },
            }
        ),
    }
)
_TURN_FAILED = json.dumps(
    {
        "type": "turn.failed",
        "error": {"message": "The 'gpt-x-test' model is not supported (model_not_found)"},
    }
)


def _adapter(error: Exception) -> CodexAdapter:
    profile = create_cli_profile(
        agent_type="codex",
        enabled=True,
        executable="codex",
        arguments=["exec", "--json"],
        input_mode="stdin",
        output_mode="json_lines",
        timeout_seconds=60.0,
        max_output_characters=50000,
    )
    return CodexAdapter(profile, FakeProcessRunner(error=error), PromptBuilder(10000))  # type: ignore[arg-type]


def _request() -> StepExecutionRequest:
    return StepExecutionRequest(
        workflow_id="wf",
        step_id="s",
        step_name="task",
        agent_type="codex",
        step_input={},
        workflow_input={},
        previous_step_outputs={},
    )


def _process_error(*lines: str) -> AgentProcessError:
    return AgentProcessError(
        "'codex' exited with code 1: Reading prompt from stdin...",
        stdout="\n".join(lines),
    )


def test_error_messages_are_extracted_from_nested_jsonl() -> None:
    stdout = "\n".join(
        [json.dumps({"type": "thread.started", "thread_id": "t"}), _MODEL_ERROR, _TURN_FAILED]
    )
    messages = codex_error_messages(stdout)
    assert messages[0].startswith("The 'gpt-x-test' model is not supported")
    assert "model_not_found" in messages[0]
    assert len(messages) == 2


def test_unusable_model_becomes_actionable_unavailable_error() -> None:
    adapter = _adapter(_process_error(_MODEL_ERROR, _TURN_FAILED))
    with pytest.raises(AgentUnavailableError) as caught:
        adapter.execute(_request())
    message = str(caught.value)
    assert "'gpt-x-test'" in message
    assert "~/.codex/config.toml" in message
    # Unavailable is a runtime-side failure: rerouted, never retried in place.
    assert caught.value.retryable is False
    assert health_for_error(caught.value.error_type) is not None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("You've hit your usage limit. Try again later.", AgentUsageLimitError),
        ("401 Unauthorized: please run codex login", AgentAuthenticationError),
        ("stream disconnected before completion", AgentOutputError),
    ],
)
def test_other_stdout_errors_are_classified(text: str, expected: type[Exception]) -> None:
    adapter = _adapter(_process_error(json.dumps({"type": "error", "message": text})))
    with pytest.raises(expected):
        adapter.execute(_request())


def test_process_error_without_jsonl_is_unchanged() -> None:
    adapter = _adapter(_process_error("not json at all"))
    with pytest.raises(AgentProcessError):
        adapter.execute(_request())


def test_status_resolver_makes_alternative_routable() -> None:
    registry = ExecutorRegistry()
    registry.register("claude_code", RecordingExecutor())
    registry.register("codex", RecordingExecutor())
    agents = ("claude_code", "codex")

    without = RegistryCandidateProvider(registry=registry, agent_types=agents)
    assert {c.status for c in without.candidates()} == {AgentStatus.UNKNOWN}

    active = {"claude_code"}
    provider = RegistryCandidateProvider(
        registry=registry,
        agent_types=agents,
        status_resolver=lambda a: AgentStatus.AVAILABLE if a in active else None,
    )
    by_agent = {c.descriptor.agent_type: c.status for c in provider.candidates()}
    assert by_agent == {"claude_code": AgentStatus.AVAILABLE, "codex": AgentStatus.UNKNOWN}


def _ready(service: AgentStatusService, agent: str) -> None:
    status = AssistantAgentStatus(agent, agent, "ready", "Signed in", installed=True)
    service._cached[agent] = (float("inf"), status)  # noqa: SLF001 - avoid real discovery


def test_unavailable_during_run_is_shown_on_indicator_and_cleared_by_success() -> None:
    service = AgentStatusService(cache_seconds=1e9)
    _ready(service, "codex")
    service.observe_event(
        SimpleNamespace(
            event_type=SimpleNamespace(value="agent.health_changed"),
            agent_id="codex",
            status="UNAVAILABLE",
            message="Codex is set to use 'gpt-x-test', which your account cannot use.",
        )
    )
    status = service.status("codex")
    assert status.state == "error"
    assert "gpt-x-test" in status.detail
    assert status.action == "retry"
    assert not status.ready

    service.observe_event(
        SimpleNamespace(event_type=SimpleNamespace(value="step.completed"), agent_id="codex")
    )
    assert service.status("codex").state == "ready"
    assert service.status("codex").execution_verified


def test_provider_failure_survives_restart_and_model_change_clears_it(tmp_path: Path) -> None:
    path = tmp_path / "agent-health.json"
    first = AgentStatusService(state_path=path, codex_model="first")
    first.record_runtime_problem("codex", "UNAVAILABLE", "Model rejected")
    first.record_runtime_problem("claude_code", "QUOTA_LIMITED", "Usage limit")

    restarted = AgentStatusService(state_path=path, codex_model="first")
    _ready(restarted, "codex")
    _ready(restarted, "claude_code")
    assert restarted.status("codex").state == "error"
    assert restarted.status("claude_code").state == "limited"

    changed_model = AgentStatusService(state_path=path, codex_model="second")
    _ready(changed_model, "codex")
    _ready(changed_model, "claude_code")
    assert changed_model.status("codex").state == "ready"
    assert changed_model.status("claude_code").state == "limited"
