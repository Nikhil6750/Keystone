"""User-controlled agent team selection and truthful model/provider identity.

Pure, dependency-light logic shared by the terminal front-end. It decides
*which agents are allowed* (the pool the existing Router/failover may use)
and *what is known about their model* -- it never routes, executes or
verifies anything itself.

**Selection modes**

- `AUTO`: any ready agent that is not excluded may be used. The Router ranks
  them (capabilities, verified history, health).
- `PREFERRED`: only the user's selected agents that are ready. Ranking and
  failover happen *inside* that team; nothing else is ever added.
- `LOCKED`: exactly one agent. The pool has a single member, so no other
  agent can ever be substituted; the agent must be ready or the run does not
  start.

**Model identity** is never assumed. It comes only from (1) an explicit
`--model`/`-m` argument in the runtime's own invocation profile, (2) the
runtime's own safely-readable config file (only the `model` key is read), or
(3) structured metadata the runtime reported for a real execution. Otherwise
it is "Default / not reported". An agent name is never used as a model name.
"""

from __future__ import annotations

import json
import os
import tomllib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

MODEL_NOT_REPORTED = "Default / not reported"

# Executable coding-agent runtimes KeyStone can orchestrate.
EXECUTION_AGENTS = ("claude_code", "codex", "antigravity", "gemini", "openrouter")

_ALIASES = {
    "claude": "claude_code",
    "claude-code": "claude_code",
    "claudecode": "claude_code",
    "claude_code": "claude_code",
    "codex": "codex",
    "antigravity": "antigravity",
    "agy": "antigravity",
    "gemini": "gemini",
    "openrouter": "openrouter",
}

# Vendor of each runtime -- a fact about the product, not about the model.
_PROVIDERS = {
    "claude_code": "Anthropic",
    "codex": "OpenAI",
    "antigravity": "Google",
    "gemini": "Google",
    "openrouter": "OpenRouter",
}

_LABELS = {
    "claude_code": "Claude Code",
    "codex": "Codex",
    "antigravity": "Antigravity",
    "gemini": "Gemini",
    "openrouter": "OpenRouter",
}


class AgentSelectionError(ValueError):
    """A user-facing selection problem, raised before anything executes."""


class SelectionMode(StrEnum):
    AUTO = "auto"
    PREFERRED = "preferred"
    LOCKED = "locked"


def agent_label(agent_type: str | None) -> str:
    if not agent_type:
        return "?"
    return _LABELS.get(agent_type, agent_type)


def provider_of(agent_type: str) -> str:
    return _PROVIDERS.get(agent_type, "Unknown")


def normalize_agent_names(raw: str | Iterable[str] | None) -> list[str]:
    """Friendly names -> canonical agent ids. Raises `AgentSelectionError`
    for anything that is not an executable agent runtime."""
    if raw is None:
        return []
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    names: list[str] = []
    for item in items:
        key = item.strip().lower()
        if not key:
            continue
        canonical = _ALIASES.get(key)
        if canonical is None:
            valid = ", ".join(sorted({*_ALIASES, "none"} - {"none"}))
            raise AgentSelectionError(f"unknown agent '{item.strip()}' (valid: {valid})")
        if canonical not in names:
            names.append(canonical)
    return names


@dataclass(frozen=True)
class SelectionRequest:
    """What the user asked for, validated."""

    mode: SelectionMode
    selected: tuple[str, ...]  # PREFERRED/LOCKED: the team; AUTO: ()
    excluded: tuple[str, ...]
    legacy_default: bool  # neither --mode nor --agents supplied


def resolve_selection(
    *,
    mode: str | None,
    agents: str | Iterable[str] | None,
    excluded: Iterable[str],
) -> SelectionRequest:
    """Apply the CLI's mode rules.

    - `--agents` without `--mode` => PREFERRED (the recommended experience).
    - neither => AUTO with the legacy defaults (backward compatible).
    - `--mode auto` takes no `--agents`; `preferred` needs at least one;
      `locked` needs exactly one.
    """
    selected = normalize_agent_names(agents)
    excluded_t = tuple(excluded)
    if mode is None:
        if selected:
            return SelectionRequest(SelectionMode.PREFERRED, tuple(selected), excluded_t, False)
        return SelectionRequest(SelectionMode.AUTO, (), excluded_t, True)
    try:
        chosen = SelectionMode(mode.strip().lower())
    except ValueError:
        raise AgentSelectionError(
            f"unknown mode '{mode}' (valid: auto, preferred, locked)"
        ) from None
    if chosen is SelectionMode.AUTO:
        if selected:
            raise AgentSelectionError(
                "--mode auto chooses agents itself; use --mode preferred to restrict the team"
            )
    elif chosen is SelectionMode.PREFERRED:
        if not selected:
            raise AgentSelectionError("--mode preferred requires --agents <a,b,...>")
    elif len(selected) != 1:
        raise AgentSelectionError("--mode locked requires exactly one agent: --agents <agent>")
    overlap = sorted(set(selected) & set(excluded_t))
    if overlap:
        raise AgentSelectionError(f"agent(s) both selected and excluded: {', '.join(overlap)}")
    return SelectionRequest(chosen, tuple(selected), excluded_t, False)


@dataclass(frozen=True)
class ModelInfo:
    model: str | None
    source: str  # invocation_argument | runtime_config | runtime_reported | not_reported

    @property
    def display(self) -> str:
        if not self.model:
            return MODEL_NOT_REPORTED
        note = {
            "invocation_argument": "configured in KeyStone",
            "runtime_config": "from runtime config",
        }.get(self.source)
        return f"{self.model} ({note})" if note else self.model


def _model_from_arguments(arguments: Sequence[str]) -> str | None:
    args = list(arguments)
    for i, arg in enumerate(args):
        if arg in ("--model", "-m") and i + 1 < len(args) and args[i + 1].strip():
            return args[i + 1].strip()
        if arg.startswith("--model=") and arg.split("=", 1)[1].strip():
            return arg.split("=", 1)[1].strip()
    return None


def _model_from_runtime_config(agent_type: str, home: Path) -> str | None:
    """Only the `model` key of the runtime's own config is read -- nothing
    else in those files is touched."""
    try:
        if agent_type == "claude_code":
            data = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
        elif agent_type == "codex":
            data = tomllib.loads((home / ".codex" / "config.toml").read_text(encoding="utf-8"))
        else:
            return None
    except (OSError, ValueError):
        return None
    value = data.get("model") if isinstance(data, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def discover_model(
    agent_type: str,
    *,
    profile_arguments: Sequence[str] = (),
    home: Path | None = None,
) -> ModelInfo:
    """Where the model is known from -- never guessed."""
    if agent_type == "openrouter":
        configured_model = os.environ.get("OPENROUTER_MODEL", "").strip()
        return (
            ModelInfo(configured_model, "invocation_argument")
            if configured_model
            else ModelInfo(None, "not_reported")
        )
    explicit = _model_from_arguments(profile_arguments)
    if explicit:
        return ModelInfo(explicit, "invocation_argument")
    configured = _model_from_runtime_config(agent_type, home or Path.home())
    if configured:
        return ModelInfo(configured, "runtime_config")
    return ModelInfo(None, "not_reported")


@dataclass(frozen=True)
class TeamMember:
    agent_type: str
    provider: str
    model: ModelInfo
    ready: bool
    excluded: bool
    selected: bool
    note: str  # human-readable state ("Ready", "Not headless-ready", ...)


@dataclass(frozen=True)
class TeamResolution:
    mode: SelectionMode
    members: tuple[TeamMember, ...]
    pool: tuple[str, ...]  # effective execution team, in display order
    error: str | None = None


def resolve_team(
    request: SelectionRequest,
    readiness: dict[str, tuple[bool, str]],
    models: dict[str, ModelInfo],
) -> TeamResolution:
    """Effective execution pool from the request and *verified* readiness.

    `readiness[agent] = (ready, note)`. An agent that is not ready never
    enters the pool -- it is shown with its reason instead. Nothing the user
    did not select is ever added in PREFERRED/LOCKED mode.
    """
    excluded = set(request.excluded)
    members: list[TeamMember] = []
    pool: list[str] = []
    order = list(request.selected) if request.selected else list(EXECUTION_AGENTS)
    for agent in order:
        ready, note = readiness.get(agent, (False, "Not installed"))
        is_excluded = agent in excluded
        eligible = ready and not is_excluded
        members.append(
            TeamMember(
                agent_type=agent,
                provider=provider_of(agent),
                model=models.get(agent, ModelInfo(None, "not_reported")),
                ready=ready,
                excluded=is_excluded,
                selected=agent in request.selected,
                note="Excluded" if is_excluded else note,
            )
        )
        if eligible:
            pool.append(agent)
    if request.mode is SelectionMode.PREFERRED or request.mode is SelectionMode.LOCKED:
        # Also list runtimes the user did NOT pick, as excluded-by-selection.
        for agent in EXECUTION_AGENTS:
            if agent not in request.selected:
                members.append(
                    TeamMember(
                        agent_type=agent,
                        provider=provider_of(agent),
                        model=models.get(agent, ModelInfo(None, "not_reported")),
                        ready=readiness.get(agent, (False, ""))[0],
                        excluded=True,
                        selected=False,
                        note="Not selected",
                    )
                )
    error = None
    if not pool:
        error = (
            f"locked agent '{agent_label(request.selected[0])}' is not ready"
            if request.mode is SelectionMode.LOCKED and request.selected
            else "no selected agent is ready to execute"
            if request.selected
            else "no agent runtime is ready to execute"
        )
    return TeamResolution(request.mode, tuple(members), tuple(pool), error)


__all__ = [
    "EXECUTION_AGENTS",
    "MODEL_NOT_REPORTED",
    "AgentSelectionError",
    "ModelInfo",
    "SelectionMode",
    "SelectionRequest",
    "TeamMember",
    "TeamResolution",
    "agent_label",
    "discover_model",
    "normalize_agent_names",
    "provider_of",
    "resolve_selection",
    "resolve_team",
]
