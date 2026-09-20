"""OpenRouter: configuration, one minimal connection test, safe errors, and an
honest role. All HTTP is served by `httpx.MockTransport` -- no network."""

import json
import logging

import httpx
import pytest

from app import cli
from app.engine.manager.errors import ManagerUnavailableError
from app.engine.manager.models import ManagerRequest
from app.integrations import openrouter
from app.integrations.nemotron.transport import HttpxNemotronTransport
from app.services.agent_team import AgentSelectionError, normalize_agent_names

SECRET = "sk-or-v1-THIS-MUST-NEVER-APPEAR-0123456789"
MODEL = "vendor/some-model"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in (
        openrouter.KEY_ENV_VAR,
        openrouter.MODEL_ENV_VAR,
        openrouter.BASE_URL_ENV_VAR,
    ):
        monkeypatch.delenv(name, raising=False)


def _configure(monkeypatch, *, key=SECRET, model=MODEL):
    if key:
        monkeypatch.setenv(openrouter.KEY_ENV_VAR, key)
    if model:
        monkeypatch.setenv(openrouter.MODEL_ENV_VAR, model)


def _transport(handler):
    return HttpxNemotronTransport(httpx_transport=httpx.MockTransport(handler))


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={"model": "vendor/some-model-2025", "choices": [{"message": {"content": "OK"}}]},
    )


# --- configuration ------------------------------------------------------------------


async def test_missing_key_and_model_are_reported_without_any_request():
    calls = []

    def handler(request):
        calls.append(request)
        return _ok(request)

    status = await openrouter.check_connection(_transport(handler))
    assert not status.configured and status.connected is None
    assert "OPENROUTER_API_KEY" in status.detail and "OPENROUTER_MODEL" in status.detail
    assert calls == []


async def test_a_key_without_a_model_is_not_configured_and_never_guesses_a_model(monkeypatch):
    _configure(monkeypatch, model=None)
    status = await openrouter.check_connection(_transport(_ok))
    assert not status.configured and status.model is None
    assert "OPENROUTER_MODEL" in status.detail
    manager, problem = openrouter.build_openrouter_manager()
    assert manager is None and "OPENROUTER_MODEL" in (problem or "")


async def test_configured_model_is_shown_and_untested_by_default_flag(monkeypatch):
    _configure(monkeypatch)
    status = await openrouter.check_connection(test=False)
    assert status.configured and status.model == MODEL and status.connected is None


# --- connection ---------------------------------------------------------------------------


async def test_connection_success_makes_one_minimal_request(monkeypatch):
    _configure(monkeypatch)
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return _ok(request)

    status = await openrouter.check_connection(_transport(handler))

    assert status.connected is True and status.detail == "connected"
    assert status.reported_model == "vendor/some-model-2025"  # only what the provider reported
    assert len(seen) == 1
    request = seen[0]
    assert str(request.url) == "https://openrouter.ai/api/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {SECRET}"
    body = json.loads(request.content)
    assert body["model"] == MODEL and body["max_tokens"] == 8
    assert "reasoning_effort" not in body  # NVIDIA-style field is not sent to OpenRouter


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (401, "authentication failed"),
        (403, "authentication failed"),
        (402, "insufficient credits"),
        (404, "model or endpoint not found"),
        (429, "rate limited"),
        (500, "unexpected status 500"),
    ],
)
async def test_http_errors_become_safe_fixed_messages(monkeypatch, status_code, expected):
    _configure(monkeypatch)

    def handler(request):
        # provider bodies are untrusted and may echo secrets: they must never surface
        return httpx.Response(status_code, text=f"boom {SECRET} {request.headers['authorization']}")

    status = await openrouter.check_connection(_transport(handler))
    assert status.connected is False and expected in status.detail
    assert SECRET not in repr(status)


async def test_timeout_and_unreachable_are_reported_safely(monkeypatch):
    _configure(monkeypatch)

    def timeout(request):
        raise httpx.ReadTimeout("slow", request=request)

    def unreachable(request):
        raise httpx.ConnectError(f"cannot connect with {SECRET}", request=request)

    assert (await openrouter.check_connection(_transport(timeout))).detail == "request timed out"
    down = await openrouter.check_connection(_transport(unreachable))
    assert down.detail == "endpoint unreachable" and SECRET not in repr(down)


async def test_malformed_success_response_is_not_reported_as_connected(monkeypatch):
    _configure(monkeypatch)
    status = await openrouter.check_connection(
        _transport(lambda r: httpx.Response(200, json={"choices": []}))
    )
    assert status.connected is False


# --- role honesty ----------------------------------------------------------------------------


def test_openrouter_has_both_roles_and_is_a_valid_execution_agent_name():
    assert "Manager/Planner" in openrouter.EXECUTION_ROLE and openrouter.EXECUTES_TASKS is True
    assert normalize_agent_names("openrouter") == ["openrouter"]
    with pytest.raises(AgentSelectionError):
        normalize_agent_names("openrouter2")


def _agent_transport(handler):
    from app.adapters.openai_agent import HttpxChatTransport

    return HttpxChatTransport(httpx_transport=httpx.MockTransport(handler))


def _tool_call_ping(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    token = body["messages"][0]["content"].split("token=")[1].split(".")[0]
    return httpx.Response(
        200,
        json={
            "model": MODEL,
            "choices": [
                {
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "c1",
                                "type": "function",
                                "function": {
                                    "name": "keystone_ping",
                                    "arguments": json.dumps({"token": token}),
                                },
                            }
                        ],
                    }
                }
            ],
        },
    )


def test_providers_command_states_both_roles_proves_tools_and_never_prints_the_key(
    monkeypatch, capsys, caplog
):
    _configure(monkeypatch)
    monkeypatch.setattr(openrouter, "HttpxNemotronTransport", lambda: _transport(_ok), raising=True)
    real_build = openrouter.build_openrouter_agent
    monkeypatch.setattr(
        openrouter,
        "build_openrouter_agent",
        lambda: real_build(transport=_agent_transport(_tool_call_ping)),
    )
    with caplog.at_level(logging.DEBUG):
        code = cli.cmd_providers(cli.build_parser().parse_args(["providers"]))
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    for expected in (
        "OpenRouter",
        "Configured: yes",
        "Connected: yes",
        f"Model: {MODEL}",
        "Role: Manager/Planner + Execution agent",
        "Execution agent: Ready",
    ):
        assert expected in out
    assert SECRET not in out and SECRET not in caplog.text


def test_providers_command_reports_a_model_without_tool_support_truthfully(monkeypatch, capsys):
    _configure(monkeypatch)
    monkeypatch.setattr(openrouter, "HttpxNemotronTransport", lambda: _transport(_ok), raising=True)
    real_build = openrouter.build_openrouter_agent

    def no_tools(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"model": MODEL, "choices": [{"message": {"content": "sure, no tools"}}]}
        )

    monkeypatch.setattr(
        openrouter,
        "build_openrouter_agent",
        lambda: real_build(transport=_agent_transport(no_tools)),
    )
    cli.cmd_providers(cli.build_parser().parse_args(["providers"]))
    out = capsys.readouterr().out
    assert "Connected: yes" in out
    assert "Execution agent: Not ready" in out
    assert "does not support KeyStone execution tools" in out


def test_providers_command_unconfigured(capsys):
    code = cli.cmd_providers(cli.build_parser().parse_args(["providers"]))
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "Configured: no" in out and "Connected: not tested" in out
    assert "Model: not configured" in out and "Execution agent: not tested" in out


# --- manager wiring ------------------------------------------------------------------------------


def test_manager_is_built_from_config_with_a_safe_identifier(monkeypatch):
    _configure(monkeypatch)
    manager, problem = openrouter.build_openrouter_manager()
    assert problem is None and manager is not None
    assert manager.identifier() == f"openrouter:{MODEL}"
    assert SECRET not in manager.identifier()


async def test_manager_errors_use_the_openrouter_label_and_never_leak_the_key(monkeypatch):
    _configure(monkeypatch)
    manager, _ = openrouter.build_openrouter_manager(
        transport=_transport(lambda r: httpx.Response(401, text=SECRET))
    )
    with pytest.raises(ManagerUnavailableError) as caught:
        await manager.propose(ManagerRequest.model_validate({"request_id": "r", "goal": "g"}))
    assert "openrouter authentication failed" in str(caught.value)
    assert SECRET not in str(caught.value)


def test_run_passes_the_manager_choice_through(monkeypatch, tmp_path):
    seen = {}

    async def fake_run(goal, root, selection, preferred, out, *, manager=None, verbose=False):
        seen["manager"] = manager
        return cli.EXIT_OK

    monkeypatch.setattr(cli, "_run_async", fake_run)
    monkeypatch.setattr(cli, "prepare_environment", lambda: None)
    monkeypatch.setattr(cli, "validate_workspace", lambda p: (str(tmp_path), None))
    args = cli.build_parser().parse_args(["run", "goal", "--manager", "openrouter"])
    assert cli.cmd_run(args) == cli.EXIT_OK and seen["manager"] == "openrouter"


# --- probe parsing: text is not required for readiness (regression) -------------------------


def _completion_with(message):
    return lambda request: httpx.Response(
        200, json={"model": "vendor/m-1", "choices": [{"message": message}]}
    )


_TOOL_CALL_NULL_CONTENT = {
    "content": None,
    "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "keystone_ping", "arguments": "{}"}}
    ],
}


async def test_connection_accepts_a_content_only_response(monkeypatch):
    _configure(monkeypatch)
    status = await openrouter.check_connection(_transport(_completion_with({"content": "OK"})))
    assert status.connected is True and status.reported_model == "vendor/m-1"


@pytest.mark.parametrize("content", [None, ""])
async def test_connection_accepts_a_tool_call_response_with_null_or_empty_content(
    monkeypatch, content
):
    _configure(monkeypatch)
    message = {**_TOOL_CALL_NULL_CONTENT, "content": content}
    status = await openrouter.check_connection(_transport(_completion_with(message)))
    assert status.connected is True and status.detail == "connected"
    assert SECRET not in repr(status)


async def test_connection_only_proves_reachability_for_an_empty_completion(monkeypatch):
    """Empty text no longer fails the *connection* check (a reasoning/tool model
    can spend the 8-token probe budget); readiness and planning stay strict."""
    _configure(monkeypatch)
    status = await openrouter.check_connection(_transport(_completion_with({"content": None})))
    assert status.connected is True


@pytest.mark.parametrize(
    "body",
    [{"choices": []}, {"choices": [{}]}, {"choices": [{"message": "text"}]}, {"unexpected": 1}],
)
async def test_connection_still_rejects_a_response_that_is_not_a_chat_completion(monkeypatch, body):
    _configure(monkeypatch)
    status = await openrouter.check_connection(_transport(lambda r: httpx.Response(200, json=body)))
    assert status.connected is False and "not a chat completion" in status.detail


def _agent_probe(monkeypatch, message):
    from app.adapters.connection import ConnectionStatus

    _configure(monkeypatch)
    agent, problem = openrouter.build_openrouter_agent(
        transport=_agent_transport(_completion_with(message))
    )
    assert agent is not None, problem
    status, reason = agent.verify_connection()
    return status is ConnectionStatus.CONNECTED, reason


def test_execution_readiness_accepts_a_valid_tool_call_with_null_content(monkeypatch):
    def echo_token(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        token = body["messages"][0]["content"].split("token=")[1].split(".")[0]
        call = {
            "id": "c1",
            "type": "function",
            "function": {"name": "keystone_ping", "arguments": json.dumps({"token": token})},
        }
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"message": {"content": None, "tool_calls": [call]}}],
            },
        )

    _configure(monkeypatch)
    agent, _ = openrouter.build_openrouter_agent(transport=_agent_transport(echo_token))
    from app.adapters.connection import ConnectionStatus

    assert agent.verify_connection()[0] is ConnectionStatus.CONNECTED


@pytest.mark.parametrize(
    ("message", "reason_fragment"),
    [
        ({"content": "I can't call tools"}, "does not support KeyStone execution tools"),
        ({"content": None}, "does not support KeyStone execution tools"),
        (
            {
                "content": None,
                "tool_calls": [{"function": {"name": "keystone_ping", "arguments": "{bad"}}],
            },
            "not a valid one",
        ),
        (
            {
                "content": None,
                "tool_calls": [{"function": {"name": "other_tool", "arguments": "{}"}}],
            },
            "not a valid one",
        ),
        (
            {
                "content": None,
                "tool_calls": [
                    {"function": {"name": "keystone_ping", "arguments": '{"token": "wrong"}'}}
                ],
            },
            "not a valid one",
        ),
        ({"content": None, "tool_calls": ["garbage"]}, "not a valid one"),
    ],
)
def test_execution_is_not_ready_without_a_genuinely_valid_tool_call(
    monkeypatch, message, reason_fragment
):
    ready, reason = _agent_probe(monkeypatch, message)
    assert ready is False and reason_fragment in reason
    assert SECRET not in reason


async def test_planner_still_requires_usable_output_and_rejects_tool_call_only(monkeypatch):
    _configure(monkeypatch)
    request = ManagerRequest.model_validate({"request_id": "r", "goal": "g"})
    from app.engine.manager.errors import ManagerInvalidResponseError

    for message in (_TOOL_CALL_NULL_CONTENT, {"content": None}, {"content": ""}):
        manager, _ = openrouter.build_openrouter_manager(
            transport=_transport(_completion_with(message))
        )
        with pytest.raises(ManagerInvalidResponseError) as caught:
            await manager.propose(request)
        assert SECRET not in str(caught.value)
