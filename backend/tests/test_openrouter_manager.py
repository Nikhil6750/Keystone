"""OpenRouter as the *planner*: the failure reason must be visible (the class
name alone hid the cause), a working call must be reported as real, and a
failed one must never look active."""

import io
import json
from datetime import UTC, datetime

import httpx
import pytest

from app import cli
from app.contracts.planning import PlanningRequest
from app.engine.manager.models import ManagerRequest
from app.engine.manager.orchestrator import ManagerOrchestrator
from app.engine.orchestration.events import OrchestrationEvent, OrchestrationEventType
from app.integrations import openrouter
from app.integrations.nemotron.transport import HttpxNemotronTransport

SECRET = "sk-or-v1-PLANNER-SECRET-9876543210"
MODEL = "vendor/planner-model"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(openrouter.KEY_ENV_VAR, SECRET)
    monkeypatch.setenv(openrouter.MODEL_ENV_VAR, MODEL)
    monkeypatch.delenv(openrouter.BASE_URL_ENV_VAR, raising=False)


def _orchestrator(handler) -> tuple[ManagerOrchestrator, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    transport = HttpxNemotronTransport(httpx_transport=httpx.MockTransport(recording))
    manager, problem = openrouter.build_openrouter_manager(transport=transport)
    assert manager is not None, problem
    return ManagerOrchestrator(manager_model=manager), seen


async def _plan(orchestrator):
    return await orchestrator.orchestrate(
        planning_request=PlanningRequest.model_validate({"goal": "Build a thing"}),
        manager_request=ManagerRequest.model_validate(
            {
                "request_id": "req-1",
                "goal": "Build a thing",
                "available_agent_types": ["claude_code"],
            }
        ),
    )


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, "openrouter authentication failed (HTTP 401)"),
        (402, "openrouter returned an unexpected status (HTTP 402)"),
        (404, "openrouter model or endpoint not found (HTTP 404)"),
        (429, "openrouter rate limited (HTTP 429)"),
        (400, "openrouter rejected the request (HTTP 400)"),
    ],
)
async def test_unavailable_error_reports_its_safe_cause_not_just_the_class_name(status, expected):
    orchestrator, _ = _orchestrator(lambda r: httpx.Response(status, text=f"leak {SECRET}"))
    result = await _plan(orchestrator)

    assert result.fallback_used is True
    (warning,) = result.warnings
    assert f"ManagerUnavailableError: {expected}" in warning
    assert "using deterministic fallback" in warning
    assert SECRET not in warning  # neither the key nor the provider body


async def test_transport_failure_cause_is_reported_safely():
    def boom(request):
        raise httpx.ConnectError(f"cannot connect {SECRET}", request=request)

    orchestrator, _ = _orchestrator(boom)
    result = await _plan(orchestrator)
    (warning,) = result.warnings
    assert "ManagerUnavailableError" in warning and "ConnectError" in warning
    assert SECRET not in warning


async def test_invalid_response_cause_is_reported():
    orchestrator, _ = _orchestrator(
        lambda r: httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]})
    )
    result = await _plan(orchestrator)
    assert result.fallback_used is True
    assert "ManagerInvalidResponseError" in result.warnings[0]


async def test_a_working_call_is_a_real_openrouter_plan_without_fallback():
    def ok(request):
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "request_id": "req-1",
                                    "provider_identifier": f"openrouter:{MODEL}",
                                    "task_proposals": [
                                        {
                                            "key": "t1",
                                            "description": "do it",
                                            "preferred_agent_types": ["claude_code"],
                                        }
                                    ],
                                }
                            )
                        }
                    }
                ],
                "echo": body["model"],
            },
        )

    orchestrator, seen = _orchestrator(ok)
    result = await _plan(orchestrator)

    assert result.manager_used is True and result.fallback_used is False
    assert result.proposal_validated is True
    assert result.manager_identifier == f"openrouter:{MODEL}"
    # the request that really went out
    (request,) = seen
    assert str(request.url) == "https://openrouter.ai/api/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {SECRET}"
    body = json.loads(request.content)
    assert body["model"] == MODEL and body["messages"] and "reasoning_effort" not in body


# --- terminal ---------------------------------------------------------------------------------


def _event(kind, seq, **fields):
    return OrchestrationEvent(
        event_id=f"e{seq}",
        execution_id="x",
        sequence=seq,
        event_type=kind,
        timestamp=datetime.now(UTC),
        **fields,
    )


def test_terminal_reports_a_failed_openrouter_plan_with_its_reason():
    buf = io.StringIO()
    r = cli.Renderer(out=buf, verbose=True, planner_name=f"OpenRouter (openrouter:{MODEL})")
    warning = (
        "manager model failed (ManagerUnavailableError: openrouter authentication failed "
        "(HTTP 401)); using deterministic fallback"
    )
    r.handle(_event(OrchestrationEventType.MANAGER_FALLBACK, 1, message=warning))
    text = buf.getvalue()
    assert "did NOT plan" in text and "authentication failed (HTTP 401)" in text
    assert "deterministic planner used instead" in text
    assert "Planned by" not in text


def test_terminal_reports_a_successful_openrouter_plan_only_when_the_call_succeeded():
    ok = io.StringIO()
    r = cli.Renderer(out=ok, verbose=True, planner_name="OpenRouter (m)")
    r.handle(_event(OrchestrationEventType.MANAGER_COMPLETED, 1, status="True"))
    r.handle(_event(OrchestrationEventType.PLANNING_COMPLETED, 2, message="task_count=3"))
    assert "Planned by OpenRouter (m) (live model call succeeded)" in ok.getvalue()

    # `manager.completed` (status True) is emitted even when the call failed;
    # the following fallback event must prevent any "Planned by" claim.
    failed = io.StringIO()
    r2 = cli.Renderer(out=failed, verbose=True, planner_name="OpenRouter (m)")
    r2.handle(_event(OrchestrationEventType.MANAGER_COMPLETED, 1, status="True"))
    r2.handle(_event(OrchestrationEventType.MANAGER_FALLBACK, 2, message="manager model failed"))
    r2.handle(_event(OrchestrationEventType.PLANNING_COMPLETED, 3, message="task_count=3"))
    assert "Planned by" not in failed.getvalue() and "did NOT plan" in failed.getvalue()


def test_without_a_configured_manager_the_old_deterministic_line_is_kept():
    buf = io.StringIO()
    r = cli.Renderer(out=buf, verbose=True)
    r.handle(_event(OrchestrationEventType.MANAGER_FALLBACK, 1))
    assert "no LLM manager available" in buf.getvalue()
