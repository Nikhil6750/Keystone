"""Claude Code / Codex status for the VS Code assistant.

Status comes from real, cheap probes only -- executable discovery, the CLI's
own `--version`, and its own auth-status command (`claude auth status`,
`codex login status`). No model call is made to show status. A runtime that
fails during a run (expired login, usage limit) is reported through the
run's health events and remembered here so the indicator stays truthful.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from app.adapters.connection import AuthenticationStatus, InstallationStatus
from app.services.runtime_discovery import get_discovery_strategy

AssistantAgentId = Literal["claude_code", "codex"]
ASSISTANT_AGENTS: tuple[AssistantAgentId, ...] = ("claude_code", "codex")

LABELS = {"claude_code": "Claude Code", "codex": "Codex"}
INSTALL_HINTS = {
    "claude_code": "npm install -g @anthropic-ai/claude-code",
    "codex": "npm install -g @openai/codex",
}
LOGIN_COMMANDS = {
    "claude_code": ["claude", "auth", "login"],
    "codex": ["codex", "login"],
}
_CACHE_SECONDS = 60.0
_RUNTIME_STATES = frozenset({"AUTH_REQUIRED", "QUOTA_LIMITED", "UNAVAILABLE"})
_LOGGER = logging.getLogger(__name__)


@dataclass
class AgentStatus:
    id: str
    label: str
    state: Literal["ready", "signed_out", "not_installed", "limited", "error", "unknown"]
    detail: str
    installed: bool
    version: str | None = None
    executable: str | None = None
    authenticated: bool | None = None
    action: Literal["install", "sign_in", "retry", None] = None
    action_command: list[str] = field(default_factory=list)
    install_hint: str | None = None
    execution_verified: bool = False

    @property
    def ready(self) -> bool:
        return self.state == "ready"

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "label": self.label,
            "state": self.state,
            "ready": self.ready,
            "detail": self.detail,
            "installed": self.installed,
            "version": self.version,
            "authenticated": self.authenticated,
            "action": self.action,
            "action_command": self.action_command,
            "install_hint": self.install_hint,
            "execution_verified": self.execution_verified,
        }


class AgentStatusService:
    """Caches discovery results; records runtime problems seen during runs."""

    def __init__(
        self,
        cache_seconds: float = _CACHE_SECONDS,
        *,
        state_path: Path | None = None,
        codex_model: str | None = None,
    ) -> None:
        self._cache_seconds = cache_seconds
        self._lock = threading.Lock()
        self._cached: dict[str, tuple[float, AgentStatus]] = {}
        self._state_path = state_path
        self._codex_model = codex_model
        self._runtime_problems = self._load()
        self._verified_agents: set[str] = set()

    def statuses(self, *, refresh: bool = False) -> list[AgentStatus]:
        return [self.status(agent, refresh=refresh) for agent in ASSISTANT_AGENTS]

    def status(self, agent_id: str, *, refresh: bool = False) -> AgentStatus:
        now = time.monotonic()
        with self._lock:
            cached = self._cached.get(agent_id)
        if cached is not None and not refresh and now - cached[0] < self._cache_seconds:
            return self._apply_problem(cached[1])
        status = discover_agent(agent_id)
        with self._lock:
            self._cached[agent_id] = (now, status)
            if refresh:
                if self._runtime_problems.pop(agent_id, None) is not None:
                    self._save_locked()
                self._verified_agents.discard(agent_id)
        return self._apply_problem(status)

    def executables(self) -> dict[str, str]:
        return {s.id: s.executable for s in self.statuses() if s.ready and s.executable}

    def is_runtime_blocked(self, agent_id: str) -> bool:
        with self._lock:
            return agent_id in self._runtime_problems

    def record_runtime_problem(self, agent_id: str, state: str, detail: str) -> None:
        """A run observed a real failure (auth expired, usage limit)."""
        if state == "AUTH_REQUIRED":
            detail = "Sign-in expired or was rejected during a run"
        elif state == "QUOTA_LIMITED":
            detail = "Usage limit reached during a run"
        detail = " ".join(detail.split())[:240]
        with self._lock:
            self._runtime_problems[agent_id] = (state, detail)
            self._verified_agents.discard(agent_id)
            self._save_locked()

    def observe_event(self, event: object) -> None:
        """Store listener: remember auth/usage problems a run actually hit,
        and clear them when the agent later completes a task."""
        event_type = getattr(getattr(event, "event_type", None), "value", "")
        agent = getattr(event, "agent_id", None)
        if agent not in ASSISTANT_AGENTS:
            return
        if event_type == "agent.health_changed":
            status = str(getattr(event, "status", "") or "")
            if status in _RUNTIME_STATES:
                self.record_runtime_problem(agent, status, str(getattr(event, "message", "") or ""))
        elif event_type == "step.completed":
            with self._lock:
                if self._runtime_problems.pop(agent, None) is not None:
                    self._save_locked()
                self._verified_agents.add(agent)

    def _load(self) -> dict[str, tuple[str, str]]:
        if self._state_path is None:
            return {}
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        problems = data.get("problems") if isinstance(data, dict) else None
        if not isinstance(problems, dict):
            return {}
        restored: dict[str, tuple[str, str]] = {}
        for agent in ASSISTANT_AGENTS:
            if agent == "codex" and data.get("codex_model") != self._codex_model:
                continue
            value = problems.get(agent)
            if (
                isinstance(value, list)
                and len(value) == 2
                and all(isinstance(v, str) for v in value)
                and value[0] in _RUNTIME_STATES
            ):
                restored[agent] = (value[0], value[1][:240])
        return restored

    def _save_locked(self) -> None:
        path = self._state_path
        if path is None:
            return
        temp: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=".agent-health-", delete=False
            ) as file:
                temp = file.name
                json.dump(
                    {"codex_model": self._codex_model, "problems": self._runtime_problems}, file
                )
            os.replace(temp, path)
        except OSError:
            _LOGGER.warning("assistant_runtime_health_save_failed")
            if temp is not None:
                with contextlib.suppress(OSError):
                    Path(temp).unlink(missing_ok=True)

    def _apply_problem(self, status: AgentStatus) -> AgentStatus:
        with self._lock:
            problem = self._runtime_problems.get(status.id)
            verified = status.id in self._verified_agents
        if status.state != "ready":
            return status
        if problem is None:
            return AgentStatus(**{**status.__dict__, "execution_verified": verified})
        state, detail = problem
        if state == "AUTH_REQUIRED":
            return AgentStatus(
                **{
                    **status.__dict__,
                    "state": "signed_out",
                    "authenticated": False,
                    "detail": detail or "Sign-in expired during a run",
                    "action": "sign_in",
                    "action_command": LOGIN_COMMANDS[status.id],
                }
            )
        if state == "QUOTA_LIMITED":
            return AgentStatus(
                **{
                    **status.__dict__,
                    "state": "limited",
                    "detail": detail or "Usage limit reached",
                    "action": "retry",
                }
            )
        if state == "UNAVAILABLE":
            return AgentStatus(
                **{
                    **status.__dict__,
                    "state": "error",
                    "detail": detail or "Stopped working during a run",
                    "action": "retry",
                }
            )
        return status


def _short_version(raw: str) -> str:
    match = re.search(r"\d+(?:\.\d+)+", raw)
    return match.group(0) if match else raw.strip()


def discover_agent(agent_id: str) -> AgentStatus:
    label = LABELS[agent_id]
    strategy = get_discovery_strategy(agent_id)
    if strategy is None:
        return AgentStatus(agent_id, label, "error", "No discovery strategy", installed=False)
    try:
        info = strategy.discover()
    except Exception as exc:  # noqa: BLE001 - discovery must never break status
        return AgentStatus(
            agent_id,
            label,
            "error",
            f"Could not inspect {label} ({type(exc).__name__})",
            installed=False,
            action="retry",
        )
    if info.installation_status is not InstallationStatus.INSTALLED:
        return AgentStatus(
            agent_id,
            label,
            "not_installed",
            f"{label} is not installed (not found on PATH)",
            installed=False,
            action="install",
            install_hint=INSTALL_HINTS[agent_id],
        )
    common = {
        "id": agent_id,
        "label": label,
        "installed": True,
        "version": info.version,
        "executable": info.executable_path,
    }
    if info.authentication_status is AuthenticationStatus.UNAUTHENTICATED:
        return AgentStatus(
            **common,  # type: ignore[arg-type]
            state="signed_out",
            detail=f"{label} is installed but not signed in",
            authenticated=False,
            action="sign_in",
            action_command=LOGIN_COMMANDS[agent_id],
        )
    if info.authentication_status is AuthenticationStatus.AUTHENTICATED:
        return AgentStatus(
            **common,  # type: ignore[arg-type]
            state="ready",
            detail="Signed in" + (f" (v{_short_version(info.version)})" if info.version else ""),
            authenticated=True,
        )
    return AgentStatus(
        **common,  # type: ignore[arg-type]
        state="unknown",
        detail=f"{label} is installed; sign-in status could not be confirmed",
        authenticated=None,
        action="sign_in",
        action_command=LOGIN_COMMANDS[agent_id],
    )


__all__ = ["ASSISTANT_AGENTS", "AgentStatus", "AgentStatusService", "discover_agent"]
