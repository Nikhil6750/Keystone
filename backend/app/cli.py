"""KeyStone terminal front-end: ``keystone run "<prompt>"`` / ``keystone agents``.

A deliberately thin surface over the *existing* orchestration stack -- it
builds no planner, router, scheduler, worktree or quality logic of its own.
`run` boots the same application lifespan the HTTP API uses (so the
`EndToEndOrchestrationService`, task worktree isolation, Stage 9D quality
factory and Stage 9E intelligence graph are wired identically), submits one
`OrchestrationRequest` through the same `OrchestrationExecutionCoordinator`
the API uses, and renders the real `OrchestrationEvent` stream. Nothing
printed is invented: every line is derived from an event, the persisted
workflow, or the final `OrchestrationResult`.

Runtime discovery reuses `app.services.runtime_discovery` /
`app.adapters.factory.activate_agent` (the "zero-config" connection system),
so users never set ``KEYSTONE_*_ENABLED`` variables by hand.

Exit codes: 0 = VERIFIED_SUCCESS, 1 = orchestration failed / not verified,
2 = usage or unsafe/unusable workspace, 130 = interrupted.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from app.services.agent_team import (
    EXECUTION_AGENTS,
    MODEL_NOT_REPORTED,
    AgentSelectionError,
    ModelInfo,
    SelectionMode,
    SelectionRequest,
    TeamResolution,
    agent_label,
    discover_model,
    normalize_agent_names,
    provider_of,
    resolve_selection,
    resolve_team,
)

if TYPE_CHECKING:
    from app.core.config import Settings
    from app.engine.orchestration.events import OrchestrationEvent
    from app.engine.orchestration.execution import (
        OrchestrationExecutionCoordinator,
        OrchestrationExecutionStore,
    )
    from app.engine.orchestration.models import OrchestrationRequest, OrchestrationResult
    from app.engine.registry import ExecutorRegistry
    from app.services.agent_availability import AgentAvailability

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130

# Demo routing *preference* (soft: it only feeds `RoutingConstraints.
# preferred_agent_types`, which the existing Router scores -- it never forces
# an assignment). Override with `--prefer` or KEYSTONE_PREFERRED_AGENTS.
DEFAULT_PREFERRED_AGENTS = ("codex", "claude_code")
# Runtimes left out of the routing pool by default. Antigravity's headless
# verification passes, but real coding tasks returned empty output on this
# machine (tripping its circuit breaker), so it is opt-in: `--exclude none`.
DEFAULT_EXCLUDED_AGENTS = ("antigravity",)

_AGENT_ORDER = EXECUTION_AGENTS


def label(agent_type: str | None) -> str:
    return agent_label(agent_type)


def normalize_agent_list(raw: str | Iterable[str] | None) -> list[str]:
    """Parse ``codex,claude`` style input into canonical agent types
    (raises `AgentSelectionError` for an unknown name)."""
    return normalize_agent_names(raw)


# --- environment / runtime bootstrap ---------------------------------------


def prepare_environment() -> None:
    """Must run before `app.core.config` is first imported: keeps KeyStone's
    own state DB out of the user's project (the default ``./keystone.db``
    would otherwise be created inside whatever repo the CLI runs in) and
    keeps INFO/WARNING logging off the terminal."""
    if not any(k in os.environ for k in ("KEYSTONE_DATABASE_URL", "DATABASE_URL")):
        state_dir = Path.home() / ".keystone"
        state_dir.mkdir(parents=True, exist_ok=True)
        os.environ["KEYSTONE_DATABASE_URL"] = f"sqlite:///{(state_dir / 'keystone.db').as_posix()}"
    # Claude's default `acceptEdits` mode blocks Bash, so a headless task can
    # never run tests. Agents only ever run inside their own task worktree
    # (never the canonical repo), which is where full execute access is
    # granted per the demo policy. Any explicit KEYSTONE_CLAUDE_CODE_ARGUMENTS
    # wins.
    os.environ.setdefault(
        "KEYSTONE_CLAUDE_CODE_ARGUMENTS",
        '["-p","--output-format","json","--permission-mode","bypassPermissions"]',
    )
    # Real coding tasks routinely exceed the 60s library default and would be
    # killed mid-work (reported as an agent timeout, then rerouted needlessly).
    os.environ.setdefault("KEYSTONE_AGENT_DEFAULT_TIMEOUT_SECONDS", "900")
    os.environ.setdefault("LOG_LEVEL", "ERROR")
    logging.getLogger("app").setLevel(logging.ERROR)


def activate_installed_agents(
    registry: ExecutorRegistry, settings: Settings
) -> dict[str, str | None]:
    """Zero-config connection: register every runtime the discovery system
    reports as installed *and* execution-capable. Returns
    ``{agent_type: error-or-None}``; nothing is faked -- an agent that cannot
    be activated is simply left unregistered."""
    from app.adapters.factory import activate_agent

    results: dict[str, str | None] = {}
    for agent_type in _AGENT_ORDER:
        try:
            ok = activate_agent(registry, settings, agent_type)
            results[agent_type] = None if ok else "not activatable"
        except Exception as exc:  # noqa: BLE001 - one bad runtime must not block others
            results[agent_type] = type(exc).__name__
    return results


def describe_availability(item: AgentAvailability) -> str:
    """Map the existing availability report onto a short user-facing status."""
    from app.adapters.connection import AuthenticationStatus, InstallationStatus

    if item.installation_status is not InstallationStatus.INSTALLED:
        return "Not installed"
    if not item.execution_supported:
        return "Runtime unavailable (installed, but not invokable as a headless agent)"
    if item.authentication_status is AuthenticationStatus.UNAUTHENTICATED:
        return "Sign-in required"
    if not item.registered:
        return "Installed (not activated)"
    if item.authentication_status is AuthenticationStatus.AUTHENTICATED:
        return "Connected"
    return "Installed (sign-in unverified; use `keystone agents --verify`)"


def is_usable(item: AgentAvailability) -> bool:
    from app.adapters.connection import AuthenticationStatus, InstallationStatus

    return (
        item.registered
        and item.execution_supported
        and item.installation_status is InstallationStatus.INSTALLED
        and item.authentication_status is not AuthenticationStatus.UNAUTHENTICATED
    )


def _cli_agent_items(items: Sequence[AgentAvailability]) -> list[AgentAvailability]:
    return [i for i in items if i.agent_type in _AGENT_ORDER]


# --- workspace validation ---------------------------------------------------


def _git(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", *args],  # noqa: S607
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def validate_workspace(path: str) -> tuple[str | None, str | None]:
    """Return ``(workspace_root, error)``. The workspace is the current
    directory and must itself be the root of an existing Git repository:
    task isolation is Git-worktree based, and KeyStone will not `git init`
    (and baseline-commit) an arbitrary folder on the user's behalf."""
    root = Path(path).resolve()
    if not root.is_dir():
        return None, f"{root} is not a directory"
    try:
        probe = _git(["rev-parse", "--show-toplevel"], str(root))
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"git is unavailable ({type(exc).__name__}); KeyStone needs git"
    if probe.returncode != 0:
        return None, (
            f"{root} is not inside a Git repository. Run `git init` (and commit) first, "
            "or cd into an existing project."
        )
    top = Path(probe.stdout.strip()).resolve()
    if top != root:
        return None, f"run keystone from the repository root ({top}), not a subdirectory"
    return str(root), None


# --- event rendering --------------------------------------------------------


@dataclass
class Renderer:
    """Turns real `OrchestrationEvent`s into terminal lines and remembers
    just enough (what it actually saw) to gate the final verdict."""

    out: TextIO
    plan_loader: object | None = None  # callable(workflow_id) -> list[str] lines
    isolation_requested: bool = True
    saw_worktree_created: bool = False
    saw_final_merge: bool = False
    final_conflict_files: tuple[str, ...] = ()
    saw_final_conflict: bool = False
    saw_worktree_fallback: bool = False
    step_status: dict[str, str] = field(default_factory=dict)
    titles: dict[str, str] = field(default_factory=dict)
    title_loader: object | None = None  # callable(workflow_id) -> {task_key: title}
    assignments: dict[str, str] = field(default_factory=dict)
    model_loader: object | None = None  # callable(workflow_id, task_key) -> list[str]
    model_defaults: dict[str, ModelInfo] = field(default_factory=dict)
    workflow_id: str | None = None
    planner_name: str | None = None
    clock: Callable[[], float] = time.monotonic
    _started_at: dict[str, float] = field(default_factory=dict)
    _last_beat: dict[str, float] = field(default_factory=dict)
    _waiting: dict[str, str] = field(default_factory=dict)
    _manager_attempted: bool = False
    _manager_fell_back: bool = False
    _seen: set[int] = field(default_factory=set)

    def say(self, text: str = "") -> None:
        print(text, file=self.out, flush=True)

    def handle(self, event: OrchestrationEvent) -> None:
        if event.sequence in self._seen:
            return
        self._seen.add(event.sequence)
        kind = event.event_type.value
        task = event.task_key
        agent = label(event.agent_id) if event.agent_id else None

        if kind == "execution.started":
            self.say("Planning...")
        elif kind == "manager.completed":
            # `status` only says a manager model was *attempted*; whether it
            # actually planned is decided by the absence of a fallback event.
            self._manager_attempted = event.status == "True"
        elif kind == "manager.fallback":
            self._manager_fell_back = True
            if self.planner_name:
                detail = event.message or "no reason reported"
                self.say(f"  {self.planner_name} did NOT plan: {detail}")
                self.say("  (deterministic planner used instead)")
            else:
                self.say("  (no LLM manager available -- deterministic planner used)")
        elif kind == "planning.completed":
            if self.planner_name and self._manager_attempted and not self._manager_fell_back:
                self.say(f"  Planned by {self.planner_name} (live model call succeeded)")
            count = event.message.split("=")[-1] if event.message else "?"
            self.say(f"  {count} tasks created")
        elif kind == "routing.started":
            self.say("Routing tasks to your team...")
        elif kind == "routing.failed":
            self.say("  ROUTING FAILED: no eligible agent for one or more tasks")
        elif kind == "agent.selected" and task and event.agent_id:
            self.assignments[task] = event.agent_id
            self.say(f"  {task} -> {agent}")
        elif kind == "workflow.created":
            self.workflow_id = event.workflow_id
            self._print_plan(event.workflow_id)
        elif kind == "workflow.started":
            self.say("Executing workflow...")
        elif kind == "task.waiting":
            reason = event.reason_category or "waiting"
            if task and self._waiting.get(task) != reason:
                self._waiting[task] = reason
                self.say(f"  [WAIT]    {self._name(task)}  ({self._wait_text(reason)})")
        elif kind == "step.started":
            self._started_at[task or "?"] = self.clock()
            self._last_beat[task or "?"] = self.clock()
            self._waiting.pop(task or "?", None)
            self.say(f"  [RUN]     {self._name(task)}")
            self.say(f"            Agent: {agent}")
            self.say(f"            Model: {self._model_line(event.agent_id, None)}")
            self.say(f"            Attempt: {event.attempt_number or 1}")
        elif kind == "execution.heartbeat":
            now = self.clock()
            if task and now - self._last_beat.get(task, 0.0) >= HEARTBEAT_PRINT_SECONDS:
                self._last_beat[task] = now
                elapsed = int(event.elapsed_seconds or 0)
                self.say(f"            {self._name(task)}: working... {elapsed}s")
        elif kind == "step.completed":
            self.step_status[task or "?"] = "completed"
            self.say(f"  [DONE]    {self._name(task)}")
            self.say(f"            Agent: {agent}")
            reported = self._reported_models(task)
            self.say(f"            Model: {self._model_line(event.agent_id, reported)}")
            self.say(f"            Elapsed: {self._elapsed(task)}")
        elif kind == "step.failed":
            self.step_status[task or "?"] = "failed"
            skipped = event.status == "skipped"
            self.say(f"  {'[SKIP]   ' if skipped else '[FAIL]   '} {self._name(task)}")
            self.say(f"            Agent: {agent}")
            if event.message:
                self.say(f"            Reason: {event.message}")
        elif kind == "task.rerouted":
            self.step_status[task or "?"] = "rerouting"
            self.say(f"  [REROUTE] {self._name(task)}")
            self.say(f"            From: {label(event.previous_agent_id)}")
            self.say(f"            To: {label(event.new_agent_id)}")
            self.say("            Reason: previous runtime failure")
        elif kind == "agent.health_changed":
            self.say(f"  Agent health: {label(event.agent_id)} -> {event.status}")
        elif kind == "file.activity":
            who = f" ({agent})" if agent else ""
            verb = {"created": "File created", "modified": "File changed"}.get(
                event.activity or "", "File changed"
            )
            self.say(f"            {verb}: {event.relative_path}{who}")
        elif kind == "workspace.created":
            if event.status == "created":
                self.saw_worktree_created = True
                self.say(f"  worktree ready for {task}: {event.relative_path}")
            else:
                self.saw_worktree_fallback = True
                self.say(f"  WARNING isolated worktree failed for {task}: {event.message}")
        elif kind == "integration.started":
            self.say(f"  Integrating {task}...")
        elif kind == "integration.completed":
            if task is None and event.status == "merged":
                self.saw_final_merge = True
                self.say("Integrated into your workspace.")
            else:
                self.say(f"  integrated {task}")
        elif kind == "integration.conflict":
            files = ", ".join(event.safe_issue_codes) or "unknown files"
            if task is None:
                self.saw_final_conflict = True
                self.final_conflict_files = event.safe_issue_codes
                self.say(f"INTEGRATION CONFLICT with your workspace (left untouched): {files}")
            else:
                self.say(f"  INTEGRATION CONFLICT for {task}: {files}")
        elif kind == "verification.started":
            self.say("Verifying...")
        elif kind == "verification.completed":
            self.say(f"  verification: {event.verification_status or 'n/a'}")
            if event.message:
                self.say(f"    {event.message}")
        elif kind == "recovery.started":
            if event.previous_agent_id or event.new_agent_id:
                self.say(
                    f"Recovery: {task} rerouted {label(event.previous_agent_id)} -> "
                    f"{label(event.new_agent_id)} ({event.reason_category or 'n/a'})"
                )
            else:
                self.say("Recovery started...")
        elif kind == "recovery.completed":
            self.say("  recovery completed")
        elif kind == "recovery.exhausted":
            self.say("  recovery exhausted")
        elif kind == "execution.failed":
            self.say(f"EXECUTION ERROR: {event.status or 'unexpected failure'}")

    def _name(self, task_key: str | None) -> str:
        title = self.titles.get(task_key or "")
        if title and len(title) > MAX_TITLE_CHARS:
            title = title[: MAX_TITLE_CHARS - 3].rstrip() + "..."
        return f"{task_key} \u00b7 {title}" if title else (task_key or "?")

    @staticmethod
    def _wait_text(reason: str) -> str:
        return {
            "dependency": "waiting for a required task",
            "agent_busy": "waiting for its agent",
            "concurrency_limit": "waiting for a free slot",
            "file_conflict": "waiting to avoid a file conflict",
        }.get(reason, reason)

    def _elapsed(self, task_key: str | None) -> str:
        started = self._started_at.get(task_key or "?")
        return f"{int(self.clock() - started)}s" if started is not None else "n/a"

    def _reported_models(self, task_key: str | None) -> list[str]:
        loader = self.model_loader
        if callable(loader) and self.workflow_id and task_key:
            try:
                return list(loader(self.workflow_id, task_key))
            except Exception:  # noqa: BLE001 - display only, never fatal
                return []
        return []

    def _model_line(self, agent_type: str | None, reported: list[str] | None) -> str:
        """Runtime-reported model (after execution) > configured model >
        'Default / not reported'. Never derived from the agent's name."""
        if reported:
            return f"{', '.join(reported)} (reported by runtime)"
        info = self.model_defaults.get(agent_type or "")
        return info.display if info is not None else MODEL_NOT_REPORTED

    def _print_plan(self, workflow_id: str | None) -> None:
        if callable(self.title_loader) and workflow_id:
            self.titles.update(self.title_loader(workflow_id))
        self.say()
        self.say("Plan:")
        loader = self.plan_loader
        lines = loader(workflow_id) if callable(loader) and workflow_id else []
        if not lines:
            self.say("  (plan details unavailable)")
        for line in lines:
            self.say(line)
        self.say()


def load_task_titles(workflow_id: str) -> dict[str, str]:
    """`{task_key: title}` from the persisted workflow (real planner output)."""
    from app.database.session import SessionLocal
    from app.services import workflow_service

    db = SessionLocal()
    try:
        workflow = workflow_service.get_workflow(db, workflow_id)
        if workflow is None:
            return {}
        return {
            str(step.input_payload["task_key"]): step.name
            for step in workflow.steps
            if step.input_payload and step.input_payload.get("task_key")
        }
    finally:
        db.close()


def load_reported_models(workflow_id: str, task_key: str) -> list[str]:
    """Model ids the runtime itself reported for the task's latest attempt
    (persisted step output metadata) -- empty when it reported none."""
    from app.database.session import SessionLocal
    from app.services import workflow_service

    db = SessionLocal()
    try:
        workflow = workflow_service.get_workflow(db, workflow_id)
        if workflow is None:
            return []
        for step in workflow.steps:
            if (step.input_payload or {}).get("task_key") != task_key:
                continue
            attempts = sorted(step.attempts, key=lambda a: a.attempt_number, reverse=True)
            for attempt in attempts:
                payload = attempt.output_payload or {}
                metadata = payload.get("metadata") if isinstance(payload, dict) else None
                models = metadata.get("models_reported") if isinstance(metadata, dict) else None
                if isinstance(models, list):
                    return [str(m) for m in models if isinstance(m, str) and m]
        return []
    finally:
        db.close()


def load_plan_lines(workflow_id: str) -> list[str]:
    """Read the persisted workflow (real planner output, post-routing)."""
    from app.database.session import SessionLocal
    from app.services import workflow_service

    db = SessionLocal()
    try:
        workflow = workflow_service.get_workflow(db, workflow_id)
        if workflow is None:
            return []
        lines: list[str] = []
        for i, step in enumerate(sorted(workflow.steps, key=lambda s: s.position), start=1):
            payload = step.input_payload or {}
            lines.append(f"[{i}] {step.name}")
            lines.append(f"    Agent: {label(step.agent_type)}")
            files = payload.get("target_files") or []
            complexity = payload.get("estimated_complexity")
            detail = []
            if files:
                detail.append("files: " + ", ".join(map(str, files[:6])))
            if complexity:
                detail.append(f"complexity: {complexity}")
            if detail:
                lines.append("    " + "; ".join(detail))
        return lines
    finally:
        db.close()


# --- commands ---------------------------------------------------------------


def _print_agent_table(
    items: Sequence[AgentAvailability],
    out: TextIO,
    models: dict[str, ModelInfo] | None = None,
) -> None:
    for item in _cli_agent_items(items):
        print(f"{label(item.agent_type):<14} {describe_availability(item)}", file=out)
        info = (models or {}).get(item.agent_type, ModelInfo(None, "not_reported"))
        print(
            f"{'':<14} Provider: {provider_of(item.agent_type)}   Model: {info.display}", file=out
        )


def cmd_agents(args: argparse.Namespace, out: TextIO | None = None) -> int:
    out = out or sys.stdout
    prepare_environment()
    from app.adapters.connection import AgentConnectionCache
    from app.core.config import get_settings
    from app.engine.registry import ExecutorRegistry
    from app.services.agent_availability import list_agent_availability
    from app.services.agent_connection import verify_agent

    settings = get_settings()
    registry = ExecutorRegistry()
    cache = AgentConnectionCache(cache_seconds=settings.agent_connection_cache_seconds)
    activate_installed_agents(registry, settings)
    if args.verify:
        print("Verifying installed agents (live headless check)...", file=out, flush=True)
        for agent_type in _AGENT_ORDER:
            try:
                registry.get(agent_type)
            except Exception:  # noqa: BLE001 - not registered => nothing to verify
                continue
            verify_agent(agent_type, settings, registry, cache)
    models = {
        a: discover_model(a, profile_arguments=profile_arguments(settings, a))
        for a in EXECUTION_AGENTS
    }
    _print_agent_table(list_agent_availability(settings, registry, cache), out, models)
    from app.integrations.openrouter import key_configured

    configured = key_configured() and bool(os.environ.get("OPENROUTER_MODEL", "").strip())
    print(
        f"{'OpenRouter':<14} "
        + (
            "Configured (run `keystone providers` to verify tool support)"
            if configured
            else "Not configured (set OPENROUTER_API_KEY and OPENROUTER_MODEL)"
        ),
        file=out,
    )
    info = models["openrouter"]
    print(f"{'':<14} Provider: {provider_of('openrouter')}   Model: {info.display}", file=out)
    return EXIT_OK


def profile_arguments(settings: Settings, agent_type: str) -> list[str]:
    """The runtime's configured invocation arguments (for an explicit --model)."""
    factory = {
        "claude_code": settings.claude_code_profile,
        "codex": settings.codex_profile,
        "antigravity": settings.antigravity_profile,
        "gemini": settings.gemini_profile,
    }.get(agent_type)
    if factory is None:
        return []
    try:
        return list(factory().arguments)
    except ValueError:
        return []


def readiness_note(connected: bool, reason: str) -> str:
    """Short user-facing state from a *real* verification result."""
    if connected:
        return "Ready"
    lowered = reason.lower()
    if "execution-ready" in lowered or "headless" in lowered:
        return "Not headless-ready"
    if "authentication required" in lowered or "log in" in lowered or "sign in" in lowered:
        return "Sign-in required"
    if "usage" in lowered and "limit" in lowered or "insufficient credits" in lowered:
        return "Usage limit reached"
    if "does not support keystone execution tools" in lowered:
        return "Model does not support execution tools"
    if "rejected the api key" in lowered or "api key is not set" in lowered:
        return "Sign-in required (API key rejected)"
    return "Not ready"


_RULE = "-" * 40
HEARTBEAT_PRINT_SECONDS = 15.0
MAX_TITLE_CHARS = 70


def render_team(
    resolution: TeamResolution,
    goal: str,
    out: TextIO,
    *,
    planner: str = "Deterministic planner",
) -> None:
    """The selected-team header. Every value is a verified fact: readiness
    comes from a live check, the model only from a credible source."""

    def say(text: str = "") -> None:
        print(text, file=out, flush=True)

    say("KEYSTONE")
    say(_RULE)
    say()
    say(f"Mode: {resolution.mode.value.capitalize()}")
    say(f"Planner: {planner}")
    say()
    say("Selected team" if resolution.mode is not SelectionMode.AUTO else "Agent runtimes")
    say()
    for member in resolution.members:
        mark = "o" if member.excluded else ("+" if member.ready else "!")
        say(f"  {mark} {agent_label(member.agent_type)}")
        say(f"    Provider: {member.provider}")
        say(f"    Model: {member.model.display}")
        say(f"    {member.note}")
    say()
    if resolution.pool:
        say("Effective execution team: " + ", ".join(agent_label(a) for a in resolution.pool))
    say(_RULE)
    say()
    say("Goal:")
    say(goal)
    say()


async def _run_async(
    goal: str,
    workspace_root: str,
    selection: SelectionRequest,
    preferred: list[str],
    out: TextIO,
    *,
    manager: str | None = None,
) -> int:
    from app.adapters.connection import ConnectionStatus
    from app.contracts.routing import RoutingConstraints
    from app.core.config import get_settings
    from app.engine.orchestration.models import OrchestrationRequest
    from app.main import app, lifespan
    from app.services.agent_availability import list_agent_availability
    from app.services.agent_connection import verify_agent

    settings = get_settings()

    def say(text: str = "") -> None:
        print(text, file=out, flush=True)

    async with lifespan(app):
        planner_name = "Deterministic planner"
        if manager == "openrouter":
            from app.integrations.openrouter import build_openrouter_manager

            manager_model, problem = build_openrouter_manager()
            if manager_model is None:
                say(f"error: {problem}")
                return EXIT_USAGE
            app.state.orchestration_manager_model = manager_model
            planner_name = f"OpenRouter ({manager_model.identifier()})"

        registry = app.state.executor_registry
        activate_installed_agents(registry, settings)
        cache = app.state.agent_connection_cache
        excluded = set(selection.excluded)
        in_scope = set(selection.selected) if selection.selected else set(EXECUTION_AGENTS)
        items = {
            i.agent_type: i
            for i in _cli_agent_items(list_agent_availability(settings, registry, cache))
        }

        # Readiness is only ever a *live* result: run the same real headless
        # check the Connect Agent flow uses (see
        # `RegistryCandidateProvider._status_for`) for every in-scope runtime.
        readiness: dict[str, tuple[bool, str]] = {}
        say("Verifying agent connections (live headless check)...")
        for agent_type in EXECUTION_AGENTS:
            item = items.get(agent_type)
            if agent_type == "openrouter":
                from app.integrations.openrouter import key_configured

                if agent_type in excluded or agent_type not in in_scope:
                    readiness[agent_type] = (False, "Not selected")
                elif not key_configured() or not os.environ.get("OPENROUTER_MODEL", "").strip():
                    readiness[agent_type] = (
                        False,
                        "Not configured (set OPENROUTER_API_KEY and OPENROUTER_MODEL)",
                    )
                else:
                    state = await asyncio.to_thread(
                        verify_agent, agent_type, settings, registry, cache
                    )
                    connected = state.connection_status is ConnectionStatus.CONNECTED
                    readiness[agent_type] = (
                        connected,
                        "Ready" if connected else readiness_note(False, state.reason),
                    )
            elif item is None:
                readiness[agent_type] = (False, "Not installed")
            elif agent_type in excluded or agent_type not in in_scope or not is_usable(item):
                readiness[agent_type] = (False, describe_availability(item))
            else:
                state = await asyncio.to_thread(verify_agent, agent_type, settings, registry, cache)
                connected = state.connection_status is ConnectionStatus.CONNECTED
                readiness[agent_type] = (connected, readiness_note(connected, state.reason))
        say()

        models = {
            a: discover_model(a, profile_arguments=profile_arguments(settings, a))
            for a in EXECUTION_AGENTS
        }
        resolution = resolve_team(selection, readiness, models)
        render_team(resolution, goal, out, planner=planner_name)
        if resolution.error:
            say(f"error: {resolution.error}")
            say("Check `keystone agents --verify`.")
            return EXIT_FAILED

        usable = list(resolution.pool)
        prefer = [a for a in preferred if a in usable]
        if prefer:
            say(f"Preference: {', '.join(label(a) for a in prefer)}")
        say(
            "Task isolation: "
            + ("git worktrees enabled" if settings.worktree_isolation_enabled else "DISABLED")
        )
        say()

        execution_id = uuid.uuid4().hex
        request = OrchestrationRequest(
            request_id=execution_id,
            goal=goal,
            workspace_root=workspace_root,
            available_agent_types=usable,
            routing_constraints=RoutingConstraints(
                preferred_agent_types=prefer, excluded_agent_types=sorted(excluded)
            ),
        )
        from app.adapters.openai_agent import set_activity_listener

        def on_tool(task_key: str, tool: str, summary: str) -> None:
            print(f"            [{task_key}] Tool: {summary}", file=out, flush=True)

        set_activity_listener(on_tool)
        renderer = Renderer(
            out=out,
            plan_loader=load_plan_lines,
            title_loader=load_task_titles,
            model_loader=load_reported_models,
            model_defaults={m.agent_type: m.model for m in resolution.members},
            planner_name=planner_name if manager else None,
            isolation_requested=settings.worktree_isolation_enabled,
        )
        try:
            return await execute_and_render(
                app.state.orchestration_execution_store,
                app.state.orchestration_execution_coordinator,
                request,
                renderer,
            )
        finally:
            set_activity_listener(None)


async def execute_and_render(
    store: OrchestrationExecutionStore,
    coordinator: OrchestrationExecutionCoordinator,
    request: OrchestrationRequest,
    renderer: Renderer,
) -> int:
    """Submit `request` through the real coordinator, render every real event
    as it arrives, and return the process exit code."""
    execution_id = request.request_id
    await coordinator.start(request)

    terminal = {"execution.completed", "execution.failed", "execution.cancelled"}
    async with store.subscribe(execution_id) as queue:
        done = False
        for event in await store.get_events(execution_id):
            renderer.handle(event)
            done = done or event.event_type.value in terminal
        while not done:
            item = await queue.get()
            if item is None:  # slow-consumer drop: fall back to history
                break
            renderer.handle(item)
            done = item.event_type.value in terminal
    await coordinator.wait_for(execution_id)
    for event in await store.get_events(execution_id):
        renderer.handle(event)  # anything missed (dedup'd by sequence)

    record = await store.get(execution_id)
    return _report(record, renderer, renderer.say)


def _report(record: object, renderer: Renderer, say_fn: Callable[..., None]) -> int:
    from app.engine.orchestration.models import OrchestrationOutcome

    result: OrchestrationResult | None = getattr(record, "result", None)
    say_fn()
    if result is None:
        say_fn(f"FAILED: {getattr(record, 'error_summary', None) or 'no result produced'}")
        return EXIT_FAILED

    say_fn(f"Agents used: {', '.join(label(a) for a in result.selected_agent_types) or 'none'}")
    say_fn(f"Attempts: {result.attempt_count}   Recovery used: {result.recovery_used}")
    if result.quality_verdict_status:
        say_fn(f"Quality verdict: {result.quality_verdict_status}")
    if result.verification_status is not None:
        say_fn(f"Verification: {result.verification_status.value}")
    for warning in result.warnings:
        say_fn(f"Warning: {warning}")
    if result.issue_codes:
        say_fn(f"Issues: {', '.join(result.issue_codes)}")

    outcome = result.outcome
    verified = outcome == OrchestrationOutcome.VERIFIED_SUCCESS
    failed_tasks = sorted(k for k, v in renderer.step_status.items() if v == "failed")
    if verified and failed_tasks:
        # Defence in depth: never print VERIFIED_SUCCESS while a task's most
        # recent execution failed, whatever the aggregate verifier said.
        say_fn()
        say_fn(f"Tasks whose last run failed: {', '.join(failed_tasks)}")
        say_fn("STEP_FAILURES")
        say_fn("The aggregate verifier passed, but a task failed; not reporting success.")
        return EXIT_FAILED
    if verified and renderer.saw_final_conflict:
        say_fn()
        say_fn("INTEGRATION_CONFLICT")
        say_fn("Work verified but could not be merged into your workspace; it was left untouched.")
        return EXIT_FAILED
    if verified and renderer.saw_worktree_created and not renderer.saw_final_merge:
        say_fn()
        say_fn("INTEGRATION_INCOMPLETE")
        say_fn("Work verified in isolation but no final merge into your workspace was reported.")
        return EXIT_FAILED
    say_fn()
    say_fn(str(outcome.value).upper())
    return EXIT_OK if verified else EXIT_FAILED


def cmd_run(args: argparse.Namespace, out: TextIO | None = None) -> int:
    out = out or sys.stdout
    goal = " ".join(args.prompt).strip()
    if not goal:
        print("error: prompt must not be empty", file=sys.stderr)
        return EXIT_USAGE
    # Validate the selection *before* anything is booted or executed.
    try:
        explicit_exclude = (
            normalize_agent_list(args.exclude)
            if args.exclude not in (None, "none")
            else ([] if args.exclude == "none" else None)
        )
        selection = resolve_selection(
            mode=getattr(args, "mode", None),
            agents=getattr(args, "agents", None),
            excluded=explicit_exclude or [],
        )
        if explicit_exclude is None:
            env_exclude = os.environ.get("KEYSTONE_EXCLUDED_AGENTS")
            if env_exclude is not None:
                selection = resolve_selection(
                    mode=getattr(args, "mode", None),
                    agents=getattr(args, "agents", None),
                    excluded=[] if env_exclude == "none" else normalize_agent_list(env_exclude),
                )
            elif selection.mode is SelectionMode.AUTO:
                # Backward-compatible default: Antigravity stays opt-in in AUTO.
                selection = SelectionRequest(
                    SelectionMode.AUTO, (), DEFAULT_EXCLUDED_AGENTS, selection.legacy_default
                )
        preferred = normalize_agent_list(
            args.prefer
            if args.prefer is not None
            else (
                os.environ.get("KEYSTONE_PREFERRED_AGENTS", ",".join(DEFAULT_PREFERRED_AGENTS))
                if selection.legacy_default
                else ""
            )
        )
    except AgentSelectionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    manager = getattr(args, "manager", None)
    workspace_root, error = validate_workspace(args.workspace or os.getcwd())
    if error or workspace_root is None:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_USAGE
    prepare_environment()
    try:
        return asyncio.run(
            _run_async(goal, workspace_root, selection, preferred, out, manager=manager)
        )
    except KeyboardInterrupt:
        print(
            "\nInterrupted. Isolated worktrees may remain under .keystone/worktrees/.",
            file=sys.stderr,
        )
        return EXIT_INTERRUPTED


def cmd_providers(args: argparse.Namespace, out: TextIO | None = None) -> int:
    """API providers. OpenRouter can plan (manager) and, when its model
    supports tool calling, execute tasks through KeyStone's confined tools;
    execution readiness is *proven* by a real tool-call probe, never assumed."""
    out = out or sys.stdout
    from app.integrations.openrouter import (
        EXECUTION_ROLE,
        build_openrouter_agent,
        check_connection,
    )

    status = asyncio.run(check_connection(test=not args.no_test))
    print("OpenRouter", file=out)
    print(f"  Configured: {'yes' if status.configured else 'no'}", file=out)
    connected = {True: "yes", False: "no", None: "not tested"}[status.connected]
    print(f"  Connected: {connected}", file=out)
    print(f"  Detail: {status.detail}", file=out)
    print(f"  Model: {status.model or 'not configured (set OPENROUTER_MODEL)'}", file=out)
    if status.reported_model:
        print(f"  Model reported by provider: {status.reported_model}", file=out)
    print(f"  Role: {EXECUTION_ROLE}", file=out)
    if status.connected:
        from app.adapters.connection import ConnectionStatus

        agent, _ = build_openrouter_agent()
        if agent is not None:
            result, reason = agent.verify_connection()
            ready = result is ConnectionStatus.CONNECTED
            print(f"  Execution agent: {'Ready' if ready else 'Not ready'} ({reason})", file=out)
            return EXIT_OK
    print("  Execution agent: not tested", file=out)
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="keystone", description="KeyStone multi-agent orchestrator"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="orchestrate a goal in the current Git repository")
    run.add_argument("prompt", nargs="+", help="what to build")
    run.add_argument("--workspace", help="override workspace (default: current directory)")
    run.add_argument(
        "--mode",
        choices=["auto", "preferred", "locked"],
        help="auto: any ready agent; preferred: only --agents; locked: exactly one --agent, "
        "no substitution (default: preferred if --agents is given, else auto)",
    )
    run.add_argument(
        "--agents",
        help="your team, e.g. claude_code,antigravity (aliases: claude, agy, codex)",
    )
    run.add_argument("--manager", choices=["openrouter"], help="use OpenRouter as the planner")
    run.add_argument(
        "--prefer",
        help="comma-separated ranking preference inside the pool "
        "(legacy default without --agents: codex,claude_code)",
    )
    run.add_argument(
        "--exclude",
        help="comma-separated agents to exclude (default: antigravity; `none` = exclude nothing)",
    )
    run.set_defaults(func=cmd_run)

    agents = sub.add_parser("agents", help="show detected agent runtimes")
    agents.add_argument("--verify", action="store_true", help="live headless check of each agent")
    agents.set_defaults(func=cmd_agents)

    providers = sub.add_parser("providers", help="show configured API providers (OpenRouter)")
    providers.add_argument("--no-test", action="store_true", help="do not make a test request")
    providers.set_defaults(func=cmd_providers)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    code: int = args.func(args)
    return code


if __name__ == "__main__":
    sys.exit(main())
