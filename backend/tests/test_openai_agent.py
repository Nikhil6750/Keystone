"""The tool-using API-model agent loop, against a scripted OpenAI-compatible
endpoint (`httpx.MockTransport`) -- no network."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.adapters.connection import ConnectionStatus, InstallationStatus
from app.adapters.exceptions import (
    AgentAuthenticationError,
    AgentConfigurationError,
    AgentOutputError,
    AgentProcessError,
    AgentTimeoutError,
    AgentUnavailableError,
    AgentUsageLimitError,
)
from app.adapters.openai_agent import (
    NO_TOOL_SUPPORT,
    HttpxChatTransport,
    OpenAICompatibleAgentAdapter,
    OpenAICompatibleConfig,
    set_activity_listener,
)
from app.engine.executor import StepExecutionRequest

SECRET = "sk-or-v1-AGENT-LOOP-SECRET-1122334455"
MODEL = "vendor/tool-model"

_TEST_PY = (
    "import unittest\nfrom hello import hello\n\n"
    "class T(unittest.TestCase):\n    def test_hello(self):\n"
    "        self.assertEqual(hello(), 'Hello from OpenRouter')\n\n"
    "if __name__ == '__main__':\n    unittest.main()\n"
)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    yield
    set_activity_listener(None)


def _config(**overrides: Any) -> OpenAICompatibleConfig:
    base = dict(
        agent_type="openrouter",
        provider_label="OpenRouter",
        base_url="https://openrouter.ai/api/v1",
        model=MODEL,
        api_key_env_var="OPENROUTER_API_KEY",
        max_iterations=8,
    )
    base.update(overrides)
    return OpenAICompatibleConfig(**base)


def _adapter(handler, **config_overrides: Any) -> OpenAICompatibleAgentAdapter:
    transport = HttpxChatTransport(httpx_transport=httpx.MockTransport(handler))
    return OpenAICompatibleAgentAdapter(_config(**config_overrides), transport=transport)


def _request(workspace: Path | None) -> StepExecutionRequest:
    return StepExecutionRequest(
        workflow_id="w",
        step_id="s",
        step_name="Create hello.py",
        agent_type="openrouter",
        step_input={
            "objective": "Create hello.py that prints Hello from OpenRouter",
            "task_key": "T1",
        },
        workflow_input={},
        previous_step_outputs={},
        workspace_root=str(workspace) if workspace else None,
    )


def _completion(message: dict[str, Any], model: str = MODEL) -> httpx.Response:
    return httpx.Response(200, json={"model": model, "choices": [{"message": message}]})


def _call(name: str, args: dict[str, Any] | str, call_id: str = "c") -> dict[str, Any]:
    raw = args if isinstance(args, str) else json.dumps(args)
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": raw}}


def _tool_turn(*calls: dict[str, Any]) -> httpx.Response:
    return _completion({"content": None, "tool_calls": list(calls)})


class Script:
    """Replays a fixed list of responses, recording every request body."""

    def __init__(self, *responses: httpx.Response | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.headers: list[httpx.Headers] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        self.headers.append(request.headers)
        item = self.responses[min(len(self.requests) - 1, len(self.responses) - 1)]
        if isinstance(item, Exception):
            raise item
        return item


# --- a complete tool loop ----------


def test_tool_loop_writes_files_runs_tests_and_completes(tmp_path):
    seen_tools: list[tuple[str, str, str]] = []
    set_activity_listener(lambda task, tool, summary: seen_tools.append((task, tool, summary)))
    script = Script(
        _tool_turn(_call("list_files", {})),
        _tool_turn(
            _call(
                "write_file",
                {
                    "path": "hello.py",
                    "content": "def hello():\n    return 'Hello from OpenRouter'\n",
                },
                "a",
            ),
            _call("write_file", {"path": "test_hello.py", "content": _TEST_PY}, "b"),
        ),
        _tool_turn(_call("run_tests", {})),
        _completion({"content": "Created hello.py and a passing test."}),
    )
    result = _adapter(script).execute(_request(tmp_path))

    assert (tmp_path / "hello.py").read_text().startswith("def hello")
    assert (tmp_path / "test_hello.py").is_file()
    assert result["content"] == "Created hello.py and a passing test."
    meta = result["metadata"]
    assert meta["execution_mode"] == "api_tools" and meta["provider"] == "OpenRouter"
    assert meta["models_reported"] == [MODEL]
    assert meta["iterations"] == 4 and meta["tool_calls"] == 4
    assert meta["tools"] == [
        "list_files",
        "write_file hello.py",
        "write_file test_hello.py",
        "run_tests",
    ]
    # KeyStone (not the model) ran the tests: their real output went back to the model
    tool_msgs = [m for m in script.requests[-1]["messages"] if m["role"] == "tool"]
    assert any("exit code 0" in m["content"] and "OK" in m["content"] for m in tool_msgs)
    # only observable tool activity is surfaced
    assert [t[0] for t in seen_tools] == ["T1"] * 4
    assert ("T1", "write_file", "write_file hello.py") in seen_tools


def test_requests_carry_tools_model_and_the_key_only_in_the_header(tmp_path):
    script = Script(_tool_turn(_call("list_files", {})), _completion({"content": "done"}))
    result = _adapter(script).execute(_request(tmp_path))
    body = script.requests[0]
    assert body["model"] == MODEL and body["tool_choice"] == "auto" and body["temperature"] == 0
    assert [t["function"]["name"] for t in body["tools"]][:3] == [
        "list_files",
        "read_file",
        "write_file",
    ]
    assert script.headers[0]["authorization"] == f"Bearer {SECRET}"
    assert SECRET not in json.dumps(script.requests) and SECRET not in json.dumps(result)


# --- bounds and malformed calls ----------


def test_a_model_that_never_stops_is_cut_off_at_the_iteration_bound(tmp_path):
    script = Script(_tool_turn(_call("list_files", {})))
    with pytest.raises(AgentOutputError, match="did not finish within 3 tool iterations"):
        _adapter(script, max_iterations=3).execute(_request(tmp_path))
    assert len(script.requests) == 3


def test_repeated_malformed_tool_calls_fail_safely(tmp_path):
    script = Script(_tool_turn(_call("write_file", "{not json")))
    with pytest.raises(AgentOutputError, match="malformed tool calls"):
        _adapter(script).execute(_request(tmp_path))
    assert list(tmp_path.iterdir()) == []


def test_a_single_malformed_call_is_reported_to_the_model_and_can_recover(tmp_path):
    script = Script(
        _tool_turn(_call("write_file", "{not json")),
        _tool_turn(_call("write_file", {"path": "a.txt", "content": "ok"})),
        _completion({"content": "done"}),
    )
    result = _adapter(script).execute(_request(tmp_path))
    assert (tmp_path / "a.txt").read_text() == "ok" and result["content"] == "done"
    first_tool_result = [m for m in script.requests[1]["messages"] if m["role"] == "tool"][0]
    assert first_tool_result["content"].startswith("error:")


def test_a_refused_tool_call_is_returned_to_the_model_and_nothing_escapes(tmp_path):
    workspace = tmp_path / "wt"
    workspace.mkdir()
    script = Script(
        _tool_turn(_call("write_file", {"path": "../escape.txt", "content": "x"})),
        _completion({"content": "gave up"}),
    )
    _adapter(script).execute(_request(workspace))
    refused = [m for m in script.requests[1]["messages"] if m["role"] == "tool"][0]["content"]
    assert "outside the task workspace" in refused
    assert not (tmp_path / "escape.txt").exists()


def test_neither_a_tool_call_nor_a_message_is_an_error(tmp_path):
    script = Script(_completion({"content": ""}))
    with pytest.raises(AgentOutputError, match="neither a tool call nor a message"):
        _adapter(script).execute(_request(tmp_path))


def test_total_time_budget_is_enforced(tmp_path):
    ticks = iter([0.0, 5.0, 999.0, 999.0])
    script = Script(_tool_turn(_call("list_files", {})))
    adapter = OpenAICompatibleAgentAdapter(
        _config(total_timeout_seconds=100),
        transport=HttpxChatTransport(httpx_transport=httpx.MockTransport(script)),
        clock=lambda: next(ticks),
    )
    with pytest.raises(AgentTimeoutError, match="total time budget"):
        adapter.execute(_request(tmp_path))


def test_no_assigned_workspace_means_no_execution():
    script = Script(_completion({"content": "x"}))
    with pytest.raises(AgentConfigurationError, match="assigned task workspace"):
        _adapter(script).execute(_request(None))
    assert script.requests == []


# --- tool-support and provider errors ----------


def test_a_model_without_tool_support_is_reported_truthfully_not_faked(tmp_path):
    script = Script(
        httpx.Response(
            404, json={"error": {"message": "No endpoints found that support tool use."}}
        )
    )
    with pytest.raises(AgentUnavailableError) as caught:
        _adapter(script).execute(_request(tmp_path))
    assert (
        str(caught.value)
        == NO_TOOL_SUPPORT
        == "Model is connected but does not support KeyStone execution tools."
    )


def test_connection_probe_requires_a_valid_tool_call():
    def text_only(request):
        return _completion({"content": "I would call the tool but here is text."})

    status, reason = _adapter(text_only).verify_connection()
    assert status is ConnectionStatus.VERIFICATION_FAILED and reason == NO_TOOL_SUPPORT

    def wrong_token(request):
        return _tool_turn(_call("keystone_ping", {"token": "not-the-token"}))

    assert _adapter(wrong_token).verify_connection()[0] is ConnectionStatus.VERIFICATION_FAILED

    def good(request):
        body = json.loads(request.content)
        token = body["messages"][0]["content"].split("token=")[1].split(".")[0]
        return _tool_turn(_call("keystone_ping", {"token": token}))

    status, reason = _adapter(good).verify_connection()
    assert status is ConnectionStatus.CONNECTED and "tool call" in reason


@pytest.mark.parametrize(
    ("status", "error", "code"),
    [
        (401, AgentAuthenticationError, "AGENT_AUTHENTICATION_ERROR"),
        (403, AgentAuthenticationError, "AGENT_AUTHENTICATION_ERROR"),
        (402, AgentUsageLimitError, "AGENT_USAGE_LIMIT_ERROR"),
        (429, AgentUsageLimitError, "AGENT_USAGE_LIMIT_ERROR"),
        (404, AgentUnavailableError, "AGENT_UNAVAILABLE"),
        (400, AgentConfigurationError, "AGENT_CONFIGURATION_ERROR"),
        (500, AgentProcessError, "AGENT_PROCESS_ERROR"),
        (503, AgentProcessError, "AGENT_PROCESS_ERROR"),
    ],
)
def test_http_failures_are_classified_and_never_leak_the_key_or_body(tmp_path, status, error, code):
    script = Script(httpx.Response(status, text=f"provider says {SECRET} and secrets"))
    with pytest.raises(error) as caught:
        _adapter(script).execute(_request(tmp_path))
    assert caught.value.error_type == code
    assert SECRET not in str(caught.value) and "provider says" not in str(caught.value)


def test_transport_timeout_and_unreachable_are_classified(tmp_path):
    with pytest.raises(AgentTimeoutError):
        _adapter(Script(httpx.ReadTimeout("slow"))).execute(_request(tmp_path))
    with pytest.raises(AgentProcessError) as caught:
        _adapter(Script(httpx.ConnectError(f"no route {SECRET}"))).execute(_request(tmp_path))
    assert SECRET not in str(caught.value)


def test_a_missing_key_is_an_authentication_error_and_makes_no_request(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY")
    script = Script(_completion({"content": "x"}))
    with pytest.raises(AgentAuthenticationError, match="API key is not set"):
        _adapter(script).execute(_request(tmp_path))
    assert script.requests == []


def test_non_chat_completion_response_is_rejected(tmp_path):
    with pytest.raises(AgentOutputError, match="not a chat completion"):
        _adapter(Script(httpx.Response(200, json={"unexpected": True}))).execute(_request(tmp_path))


def test_detect_reflects_configuration(monkeypatch):
    adapter = _adapter(Script())
    assert adapter.detect() is InstallationStatus.INSTALLED
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert adapter.detect() is InstallationStatus.NOT_INSTALLED
