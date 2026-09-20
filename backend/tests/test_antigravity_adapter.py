"""Tests for the Google Antigravity adapter's real `agy -p` contract."""

import pytest

from app.adapters.antigravity import AntigravityAdapter
from app.adapters.exceptions import AgentOutputError
from app.adapters.process_runner import ProcessResult
from app.adapters.prompt_builder import PromptBuilder
from app.adapters.types import CLIProfile, create_cli_profile
from app.engine.executor import StepExecutionRequest
from tests.support.fakes import FakeProcessRunner


def _profile() -> CLIProfile:
    return create_cli_profile(
        agent_type="antigravity",
        enabled=True,
        executable="agy",
        arguments=["-p", "{prompt}"],
        input_mode="prompt_argument",
        output_mode="text",
        timeout_seconds=300.0,
        max_output_characters=50000,
    )


def _request() -> StepExecutionRequest:
    return StepExecutionRequest(
        workflow_id="wf-1",
        step_id="step-1",
        step_name="antigravity-step",
        agent_type="antigravity",
        step_input={},
        workflow_input={},
        previous_step_outputs={},
    )


def test_parses_plain_text_result() -> None:
    runner = FakeProcessRunner(
        result=ProcessResult(exit_code=0, stdout="  final response\n", stderr="")
    )
    adapter = AntigravityAdapter(_profile(), runner, PromptBuilder(max_prompt_characters=10000))

    result = adapter.execute(_request())

    assert result["content"] == "final response"
    assert result["agent_type"] == "antigravity"
    assert result["metadata"]["execution_mode"] == "local_cli"


def test_invokes_agy_with_p_and_one_prompt_argument() -> None:
    runner = FakeProcessRunner(result=ProcessResult(exit_code=0, stdout="done", stderr=""))
    adapter = AntigravityAdapter(_profile(), runner, PromptBuilder(max_prompt_characters=10000))

    adapter.execute(_request())

    executable, arguments = runner.calls[0]
    assert executable == "agy"
    assert arguments[0] == "-p"
    assert len(arguments) == 2
    assert "wf-1" in arguments[1]


def test_empty_text_output_raises_agent_output_error() -> None:
    runner = FakeProcessRunner(result=ProcessResult(exit_code=0, stdout="   ", stderr=""))
    adapter = AntigravityAdapter(_profile(), runner, PromptBuilder(max_prompt_characters=10000))

    with pytest.raises(AgentOutputError):
        adapter.execute(_request())


def test_never_labeled_as_gemini() -> None:
    runner = FakeProcessRunner(result=ProcessResult(exit_code=0, stdout="ok", stderr=""))
    adapter = AntigravityAdapter(_profile(), runner, PromptBuilder(max_prompt_characters=10000))

    result = adapter.execute(_request())

    assert result["agent_type"] == "antigravity"
    assert result["agent_type"] != "gemini"


# --- execution-readiness probe (live-observed agy behaviour) -----------------


class _ProbeRunner:
    """Simulates agy: optionally denies the command, or writes the probe file
    (the token is echoed inside the prompt the adapter sends)."""

    def __init__(self, behaviour: str) -> None:
        self.behaviour = behaviour

    def run(self, executable, arguments, *, cwd=None, **kwargs):
        import re
        from pathlib import Path

        from app.adapters.exceptions import AgentProcessError
        from app.adapters.process_runner import ProcessResult

        prompt = arguments[-1]
        if "keystone_probe.txt" in prompt:
            if self.behaviour == "denied":
                raise AgentProcessError(
                    "'agy' exited with code 1: Error: permission check failed for command"
                )
            token = re.search(r"write\('(.+?)'\)", prompt).group(1)
            if self.behaviour == "writes":
                (Path(cwd) / "keystone_probe.txt").write_text(token)
            return ProcessResult(exit_code=0, stdout="DONE", stderr="")
        token = re.search(r"exactly (KEYSTONE_\w+)", prompt).group(1)
        return ProcessResult(exit_code=0, stdout=token, stderr="")


def _agy(behaviour: str):
    return AntigravityAdapter(_profile(), _ProbeRunner(behaviour), PromptBuilder(20000))


def test_signed_in_but_permission_denied_is_not_execution_ready():
    from app.adapters.connection import ConnectionStatus

    status, reason = _agy("denied").verify_connection()
    assert status is ConnectionStatus.VERIFICATION_FAILED
    assert "not headless execution-ready" in reason


def test_agent_claiming_done_without_the_file_is_not_execution_ready():
    from app.adapters.connection import ConnectionStatus

    status, _ = _agy("claims_only").verify_connection()
    assert status is ConnectionStatus.VERIFICATION_FAILED


def test_real_tool_effect_in_assigned_directory_is_execution_ready():
    from app.adapters.connection import ConnectionStatus

    status, _ = _agy("writes").verify_connection()
    assert status is ConnectionStatus.CONNECTED
