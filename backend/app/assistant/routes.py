"""HTTP API for the KeyStone VS Code assistant (`/api/v1/assistant/...`).

The extension talks only to these endpoints (plus the existing SSE event
stream). Every response is built from real state: agent probes, the
execution store, persisted workflow steps, and the orchestration result.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.adapters.factory import activate_agent
from app.assistant.agents import ASSISTANT_AGENTS, AgentStatusService
from app.assistant.checks import redact
from app.assistant.workspace import (
    apply_branch_to_working_tree,
    initialize_repository,
    inspect_workspace,
)
from app.contracts.routing import RoutingConstraints
from app.core.config import get_settings
from app.database.session import SessionLocal
from app.engine.orchestration.models import OrchestrationRequest
from app.services import workflow_service

router = APIRouter(prefix="/assistant", tags=["assistant"])

_MAX_SUMMARY_CHARS = 3000
_MAX_ERROR_CHARS = 500


class WorkspaceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workspace_root: str = Field(min_length=1, max_length=1000)


class InitBody(WorkspaceBody):
    initial_commit: bool = False


class ApplyBranchBody(WorkspaceBody):
    branch: str = Field(min_length=1, max_length=300)


class RunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    goal: str = Field(min_length=1, max_length=4000)
    workspace_root: str = Field(min_length=1, max_length=1000)
    conversation_context: str | None = Field(default=None, max_length=12000)
    references: list[str] = Field(default_factory=list, max_length=50)
    # Optional advanced restriction; default = every ready agent.
    agents: list[str] | None = None
    run_checks: bool = True


def _status_service(request: Request) -> AgentStatusService:
    service = getattr(request.app.state, "assistant_agent_status", None)
    if service is None:
        service = AgentStatusService()
        request.app.state.assistant_agent_status = service
    return service


class AssistantAPIError(Exception):
    """A user-facing, already-safe assistant error with a stable code."""

    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra


def _error(status: int, code: str, message: str, **extra: Any) -> AssistantAPIError:
    return AssistantAPIError(status, code, message, **extra)


def register_assistant(app: FastAPI) -> None:
    """Mount the assistant routes and their error envelope."""

    @app.exception_handler(AssistantAPIError)
    async def _assistant_error(_: Request, exc: AssistantAPIError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"code": exc.code, "message": exc.message, **exc.extra}},
        )

    app.include_router(router, prefix="/api/v1")


@router.get("/agents")
async def list_agents(request: Request, refresh: bool = False) -> dict[str, Any]:
    service = _status_service(request)
    statuses = await asyncio.to_thread(service.statuses, refresh=refresh)
    return {"agents": [s.to_dict() for s in statuses]}


@router.post("/workspace/preflight")
async def preflight(body: WorkspaceBody) -> dict[str, Any]:
    status = await asyncio.to_thread(inspect_workspace, body.workspace_root)
    return status.to_dict()


@router.post("/workspace/init")
async def init_workspace(body: InitBody) -> dict[str, Any]:
    status = await asyncio.to_thread(
        initialize_repository, body.workspace_root, initial_commit=body.initial_commit
    )
    return status.to_dict()


@router.post("/workspace/apply-branch")
async def apply_branch(body: ApplyBranchBody) -> dict[str, Any]:
    ok, message = await asyncio.to_thread(
        apply_branch_to_working_tree, body.workspace_root, body.branch
    )
    return {"ok": ok, "message": message}


@router.post("/runs", status_code=202)
async def start_run(body: RunBody, request: Request) -> dict[str, Any]:
    workspace = await asyncio.to_thread(inspect_workspace, body.workspace_root)
    if not workspace.ok:
        raise _error(409, "WORKSPACE_NOT_READY", workspace.message, workspace=workspace.to_dict())

    service = _status_service(request)
    statuses = await asyncio.to_thread(service.statuses)
    allowed = set(body.agents or ASSISTANT_AGENTS)
    ready = [s for s in statuses if s.ready and s.id in allowed]
    if not ready:
        reasons = "; ".join(f"{s.label}: {s.detail}" for s in statuses)
        raise _error(
            409,
            "NO_AGENT_AVAILABLE",
            "Neither Claude Code nor Codex is ready. " + reasons,
            agents=[s.to_dict() for s in statuses],
        )

    settings = get_settings()
    registry = request.app.state.executor_registry
    activated: list[str] = []
    for status in ready:
        ok = await asyncio.to_thread(activate_agent, registry, settings, status.id)
        if ok:
            activated.append(status.id)
    if not activated:
        raise _error(409, "NO_AGENT_AVAILABLE", "No agent could be activated for execution.")

    execution_id = uuid.uuid4().hex
    orchestration_request = OrchestrationRequest(
        request_id=execution_id,
        goal=body.goal,
        workspace_root=workspace.root,
        available_agent_types=activated,
        routing_constraints=RoutingConstraints(),
        allow_repository_init=False,
        require_isolation=True,
        integration_mode="working_tree",
        planning_mode="agent",
        integration_checks=body.run_checks,
        conversation_context=body.conversation_context,
        references=body.references,
    )
    coordinator = request.app.state.orchestration_execution_coordinator
    await coordinator.start(orchestration_request)
    unavailable = [s.to_dict() for s in statuses if s.id not in activated]
    return {
        "execution_id": execution_id,
        "agents": activated,
        "single_agent": len(activated) == 1,
        "unavailable_agents": unavailable,
        "workspace": workspace.to_dict(),
    }


@router.post("/runs/{execution_id}/cancel")
async def cancel_run(execution_id: str, request: Request) -> dict[str, Any]:
    coordinator = request.app.state.orchestration_execution_coordinator
    cancelled = await coordinator.cancel(execution_id)
    return {"execution_id": execution_id, "cancel_requested": cancelled}


def _bounded(text: str | None, limit: int) -> str | None:
    if not text:
        return None
    clean = redact(text).strip()
    return clean if len(clean) <= limit else clean[:limit].rstrip() + " ..."


_WS_RE = re.compile(r"\s+")


def _task_rows(workflow_ids: list[str]) -> list[dict[str, Any]]:
    """Merge task state across the main workflow and any recovery workflows
    (a later workflow's step supersedes an earlier one for the same task)."""
    rows: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    db = SessionLocal()
    try:
        for workflow_id in workflow_ids:
            workflow = workflow_service.get_workflow(db, workflow_id)
            if workflow is None:
                continue
            for step in sorted(workflow.steps, key=lambda s: s.position):
                payload = dict(step.input_payload or {})
                key = str(payload.get("task_key") or step.name)
                attempts = sorted(step.attempts, key=lambda a: a.attempt_number)
                last = attempts[-1] if attempts else None
                content = None
                if last is not None and isinstance(last.output_payload, dict):
                    content = last.output_payload.get("content")
                row = rows.get(key)
                if row is None:
                    order.append(key)
                    row = {"key": key, "attempts": 0, "agents": []}
                    rows[key] = row
                row.update(
                    {
                        "title": step.name,
                        "agent": step.agent_type,
                        "status": str(
                            step.status.value if hasattr(step.status, "value") else step.status
                        ),
                        "depends_on": list(payload.get("depends_on") or []),
                        "planned_files": list(payload.get("target_files") or []),
                        "instructions": _bounded(str(payload.get("instructions") or ""), 1500),
                        "acceptance_criteria": list(payload.get("acceptance_criteria") or []),
                        "kind": payload.get("task_kind"),
                        "planned_agent": payload.get("preferred_agent"),
                    }
                )
                row["attempts"] += len(attempts)
                if step.agent_type not in row["agents"]:
                    row["agents"].append(step.agent_type)
                if isinstance(content, str) and content.strip():
                    row["summary"] = _bounded(content, _MAX_SUMMARY_CHARS)
                error = (last.error_message if last is not None else None) or step.error_message
                row["error"] = _bounded(_WS_RE.sub(" ", error) if error else None, _MAX_ERROR_CHARS)
    finally:
        db.close()
    return [rows[k] for k in order]


@router.get("/runs/{execution_id}")
async def run_details(execution_id: str, request: Request) -> dict[str, Any]:
    store = request.app.state.orchestration_execution_store
    record = await store.get(execution_id)
    if record is None:
        raise _error(404, "NOT_FOUND", "Unknown run.")
    events = await store.get_events(execution_id)
    result = record.result
    workflow_ids: list[str] = list(result.workflow_ids) if result and result.workflow_ids else []
    if not workflow_ids:
        workflow_ids = list(dict.fromkeys(e.workflow_id for e in events if e.workflow_id))
    plan_event = next((e for e in events if e.event_type.value == "planning.completed"), None)
    tasks = await asyncio.to_thread(_task_rows, workflow_ids) if workflow_ids else []
    changes = {key: list(files) for key, files in (result.task_changes if result else ())}
    for task in tasks:
        task["files_changed"] = changes.get(task["key"], [])
    details: dict[str, Any] = {
        "execution_id": execution_id,
        "job_status": record.status.value,
        "error_summary": record.error_summary,
        "planner": (result.planner if result else None)
        or (plan_event.status if plan_event else None),
        "tasks": tasks,
    }
    if result is not None:
        details.update(
            {
                "outcome": result.outcome.value,
                "agents_used": list(result.selected_agent_types),
                "warnings": [_bounded(w, 400) for w in result.warnings],
                "issue_codes": list(result.issue_codes),
                "files_applied": list(result.files_applied),
                "preserved_branch": result.preserved_branch,
                "repair_files": changes.get("repair", []),
                "checks": [
                    {
                        "name": c.name,
                        "command": c.command,
                        "status": c.status,
                        "exit_code": c.exit_code,
                        "duration_seconds": c.duration_seconds,
                        "output_tail": c.output_tail,
                    }
                    for c in result.integration_checks
                ],
                "attempt_count": result.attempt_count,
                "recovery_used": result.recovery_used,
            }
        )
    return details


__all__ = ["AssistantAPIError", "register_assistant", "router"]
