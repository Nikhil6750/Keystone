"""User-controlled agent selection (AUTO / PREFERRED / LOCKED) and truthful
model/provider display."""

import io
import json
from types import SimpleNamespace
from typing import Any

import pytest

from app import cli
from app.adapters.claude_code import _models_reported
from app.engine.orchestration.events import OrchestrationEventType
from app.engine.orchestration.models import OrchestrationOutcome
from app.services.agent_team import (
    MODEL_NOT_REPORTED,
    AgentSelectionError,
    ModelInfo,
    SelectionMode,
    discover_model,
    normalize_agent_names,
    resolve_selection,
    resolve_team,
)
from tests.test_agent_failover import _EMPTY, _Agent, _request, _service, _Sink

# --- aliases / validation -----------------------------------------------------


def test_friendly_aliases_normalize_to_canonical_ids():
    assert normalize_agent_names("claude, Codex ,agy,claude-code") == [
        "claude_code",
        "codex",
        "antigravity",
    ]


def test_invalid_agent_name_is_rejected_with_a_clear_message():
    with pytest.raises(AgentSelectionError, match="unknown agent 'gpt'"):
        normalize_agent_names("claude,gpt")


def test_openrouter_is_an_execution_agent_alias():
    assert normalize_agent_names("claude, openrouter") == ["claude_code", "openrouter"]


# --- mode semantics -------------------------------------------------------------


def test_agents_without_mode_means_preferred():
    sel = resolve_selection(mode=None, agents="claude,antigravity", excluded=[])
    assert sel.mode is SelectionMode.PREFERRED
    assert sel.selected == ("claude_code", "antigravity")
    assert not sel.legacy_default


def test_no_mode_and_no_agents_is_the_legacy_auto_default():
    sel = resolve_selection(mode=None, agents=None, excluded=[])
    assert sel.mode is SelectionMode.AUTO and sel.legacy_default and sel.selected == ()


@pytest.mark.parametrize(
    ("mode", "agents", "message"),
    [
        ("auto", "claude", "chooses agents itself"),
        ("preferred", None, "requires --agents"),
        ("locked", None, "exactly one agent"),
        ("locked", "claude,codex", "exactly one agent"),
        ("bogus", "claude", "unknown mode"),
    ],
)
def test_invalid_mode_combinations_fail_before_execution(mode, agents, message):
    with pytest.raises(AgentSelectionError, match=message):
        resolve_selection(mode=mode, agents=agents, excluded=[])


def test_selecting_and_excluding_the_same_agent_is_rejected():
    with pytest.raises(AgentSelectionError, match="both selected and excluded"):
        resolve_selection(mode="preferred", agents="claude", excluded=["claude_code"])


def _models() -> dict[str, ModelInfo]:
    return {}


def test_preferred_pool_contains_only_selected_ready_agents():
    sel = resolve_selection(mode="preferred", agents="claude,antigravity", excluded=[])
    readiness = {
        "claude_code": (True, "Ready"),
        "antigravity": (False, "Not headless-ready"),
        "codex": (True, "Ready"),  # ready, but NOT selected -> must never be added
    }
    team = resolve_team(sel, readiness, _models())
    assert team.pool == ("claude_code",)
    by_agent = {m.agent_type: m for m in team.members}
    assert (
        by_agent["antigravity"].note == "Not headless-ready" and not by_agent["antigravity"].ready
    )
    assert by_agent["codex"].note == "Not selected" and by_agent["codex"].excluded
    assert team.error is None


def test_locked_mode_requires_its_agent_to_be_ready_and_never_falls_back():
    sel = resolve_selection(mode="locked", agents="claude", excluded=[])
    team = resolve_team(
        sel, {"claude_code": (False, "Sign-in required"), "codex": (True, "Ready")}, {}
    )
    assert team.pool == ()
    assert team.error == "locked agent 'Claude Code' is not ready"
    ok = resolve_team(sel, {"claude_code": (True, "Ready"), "codex": (True, "Ready")}, {})
    assert ok.pool == ("claude_code",)


def test_auto_pool_respects_readiness_and_exclusions():
    sel = resolve_selection(mode="auto", agents=None, excluded=["codex"])
    readiness = {
        "claude_code": (True, "Ready"),
        "codex": (True, "Ready"),
        "antigravity": (False, "Not headless-ready"),
        "gemini": (False, "Not installed"),
    }
    team = resolve_team(sel, readiness, _models())
    assert team.pool == ("claude_code",)


def test_nothing_ready_is_reported_not_papered_over():
    sel = resolve_selection(mode="preferred", agents="antigravity", excluded=[])
    team = resolve_team(sel, {"antigravity": (False, "Not headless-ready")}, {})
    assert team.pool == () and "no selected agent is ready" in (team.error or "")


# --- CLI wiring ---------------------------------------------------------------------


def _capture_run(monkeypatch, tmp_path, argv):
    """Run `cmd_run` with the heavy async part replaced by a recorder."""
    seen: dict[str, Any] = {}

    async def fake_run(goal, root, selection, preferred, out, *, manager=None, verbose=False):
        seen.update(selection=selection, preferred=preferred, manager=manager)
        return 0

    monkeypatch.setattr(cli, "_run_async", fake_run)
    monkeypatch.setattr(cli, "prepare_environment", lambda: None)
    monkeypatch.setattr(cli, "validate_workspace", lambda p: (str(tmp_path), None))
    monkeypatch.delenv("KEYSTONE_EXCLUDED_AGENTS", raising=False)
    monkeypatch.delenv("KEYSTONE_PREFERRED_AGENTS", raising=False)
    args = cli.build_parser().parse_args(["run", *argv])
    return cli.cmd_run(args), seen


def test_cli_agents_flag_selects_a_preferred_team_with_no_default_exclusions(monkeypatch, tmp_path):
    code, seen = _capture_run(monkeypatch, tmp_path, ["goal", "--agents", "claude,antigravity"])
    sel = seen["selection"]
    assert code == 0
    assert sel.mode is SelectionMode.PREFERRED and sel.selected == ("claude_code", "antigravity")
    assert sel.excluded == ()  # the user's own selection is never silently excluded
    assert seen["preferred"] == []


def test_cli_locked_mode_is_single_agent(monkeypatch, tmp_path):
    _, seen = _capture_run(
        monkeypatch, tmp_path, ["goal", "--mode", "locked", "--agents", "claude"]
    )
    assert seen["selection"].mode is SelectionMode.LOCKED
    assert seen["selection"].selected == ("claude_code",)


def test_cli_legacy_default_is_unchanged(monkeypatch, tmp_path):
    _, seen = _capture_run(monkeypatch, tmp_path, ["goal"])
    sel = seen["selection"]
    assert sel.mode is SelectionMode.AUTO and sel.excluded == ("antigravity",)
    assert seen["preferred"] == ["codex", "claude_code"]


def test_cli_invalid_agent_fails_before_anything_runs(monkeypatch, tmp_path, capsys):
    code, seen = _capture_run(monkeypatch, tmp_path, ["goal", "--agents", "claude,nope"])
    assert code == cli.EXIT_USAGE and seen == {}
    assert "unknown agent 'nope'" in capsys.readouterr().err


def test_cli_invalid_mode_combination_fails_before_anything_runs(monkeypatch, tmp_path, capsys):
    code, seen = _capture_run(monkeypatch, tmp_path, ["goal", "--mode", "locked"])
    assert code == cli.EXIT_USAGE and seen == {}
    assert "exactly one agent" in capsys.readouterr().err


# --- failover stays inside the selected team; locked never substitutes ------------------


async def test_preferred_failover_stays_inside_the_selected_team(db_session):
    bad, good, outsider = _Agent("bad", _EMPTY), _Agent("good"), _Agent("outsider")
    sink = _Sink()
    service = _service(db_session, {"bad": bad, "good": good, "outsider": outsider}, sink)

    result = await service.orchestrate(_request(["bad", "good"], preferred_agent_types=["bad"]))

    assert result.outcome == OrchestrationOutcome.VERIFIED_SUCCESS
    assert bad.calls and good.calls
    assert outsider.calls == []  # registered and healthy, but not in the user's team
    assert all(e.new_agent_id == "good" for e in sink.of(OrchestrationEventType.TASK_REROUTED))


async def test_locked_single_agent_never_reroutes_and_reports_its_failure(db_session):
    bad, good = _Agent("bad", _EMPTY), _Agent("good")
    sink = _Sink()
    service = _service(db_session, {"bad": bad, "good": good}, sink)

    result = await service.orchestrate(_request(["bad"]))

    assert result.outcome != OrchestrationOutcome.VERIFIED_SUCCESS
    assert good.calls == []
    assert sink.of(OrchestrationEventType.TASK_REROUTED) == []
    failed = [e for e in sink.of(OrchestrationEventType.STEP_FAILED) if e.status == "failed"]
    assert failed and "empty text output" in (failed[0].message or "")


# --- model identity is never fabricated ---------------------------------------------------


def test_unknown_model_displays_default_not_reported(tmp_path):
    info = discover_model("antigravity", home=tmp_path)
    assert info.model is None and info.display == MODEL_NOT_REPORTED == "Default / not reported"


def test_agent_name_is_never_used_as_a_model(tmp_path):
    for agent in ("claude_code", "codex", "antigravity", "gemini"):
        assert discover_model(agent, home=tmp_path).model is None


def test_explicit_invocation_argument_wins(tmp_path):
    assert discover_model("codex", profile_arguments=["exec", "--model", "m-1"], home=tmp_path) == (
        ModelInfo("m-1", "invocation_argument")
    )
    assert (
        discover_model("claude_code", profile_arguments=["--model=x-2"], home=tmp_path).model
        == "x-2"
    )


def test_model_from_the_runtimes_own_config_only(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps({"model": "sonnet", "theme": "dark", "env": {"TOKEN": "secret"}})
    )
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "config.toml").write_text(
        'model = "codex-model-x"\n[projects.a]\nk = 1\n'
    )
    assert discover_model("claude_code", home=tmp_path) == ModelInfo("sonnet", "runtime_config")
    assert discover_model("codex", home=tmp_path) == ModelInfo("codex-model-x", "runtime_config")
    assert discover_model("antigravity", home=tmp_path).model is None  # nothing credible to read


def test_malformed_runtime_config_yields_not_reported(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text("{not json")
    assert discover_model("claude_code", home=tmp_path).model is None


def test_models_reported_by_claude_lead_with_the_costliest_model():
    parsed = {
        "modelUsage": {
            "small-helper": {"costUSD": 0.0005},
            "main-model": {"costUSD": 0.08},
        }
    }
    assert _models_reported(parsed) == ["main-model", "small-helper"]
    assert _models_reported({}) == []
    assert _models_reported({"modelUsage": "garbage"}) == []


# --- rendering --------------------------------------------------------------------------------


def test_selected_team_rendering_shows_mode_provider_model_and_truthful_status(tmp_path):
    sel = resolve_selection(mode="preferred", agents="claude,antigravity", excluded=[])
    readiness = {
        "claude_code": (True, "Ready"),
        "antigravity": (False, "Not headless-ready"),
        "codex": (True, "Ready"),
    }
    models = {"claude_code": ModelInfo("sonnet", "runtime_config")}
    buf = io.StringIO()
    cli.render_team(resolve_team(sel, readiness, models), "Build X", buf)
    text = buf.getvalue()
    assert "Mode: Preferred" in text
    assert "Selected team" in text
    assert "+ Claude Code" in text and "Provider: Anthropic" in text and "Model: sonnet" in text
    assert "! Antigravity" in text and "Provider: Google" in text
    assert "Not headless-ready" in text
    assert "o Codex" in text and "Not selected" in text
    assert "Effective execution team: Claude Code" in text
    assert text.count("Model: Default / not reported") >= 1
    assert "Goal:\nBuild X" in text


def test_task_status_lines_show_agent_model_attempt_and_elapsed():
    from datetime import UTC, datetime

    from app.engine.orchestration.events import OrchestrationEvent

    def ev(kind, seq, **kw):
        return OrchestrationEvent(
            event_id=f"e{seq}",
            execution_id="x",
            sequence=seq,
            event_type=kind,
            timestamp=datetime.now(UTC),
            **kw,
        )

    ticks = iter([100.0, 100.0, 112.0])
    buf = io.StringIO()
    r = cli.Renderer(
        out=buf,
        verbose=True,
        titles={"T1": "Build frontend"},
        model_defaults={"claude_code": ModelInfo(None, "not_reported")},
        model_loader=lambda wf, t: ["claude-x"],
        clock=lambda: next(ticks),
    )
    r.workflow_id = "wf"
    r.handle(
        ev(OrchestrationEventType.TASK_WAITING, 1, task_key="T2", reason_category="dependency")
    )
    r.handle(
        ev(
            OrchestrationEventType.STEP_STARTED,
            2,
            task_key="T1",
            agent_id="claude_code",
            attempt_number=1,
        )
    )
    r.handle(ev(OrchestrationEventType.STEP_COMPLETED, 3, task_key="T1", agent_id="claude_code"))
    text = buf.getvalue()
    assert "[WAIT]    T2" in text and "waiting for a required task" in text
    assert "[RUN]     T1 · Build frontend" in text
    assert "Model: Default / not reported" in text  # before the runtime has reported anything
    assert "Model: claude-x (reported by runtime)" in text  # after: only what it reported
    assert "Elapsed: 12s" in text


def test_heartbeat_prints_only_elapsed_time_and_is_rate_limited():
    from datetime import UTC, datetime

    from app.engine.orchestration.events import OrchestrationEvent

    def beat(seq, elapsed):
        return OrchestrationEvent(
            event_id=f"b{seq}",
            execution_id="x",
            sequence=seq,
            event_type=OrchestrationEventType.EXECUTION_HEARTBEAT,
            timestamp=datetime.now(UTC),
            task_key="T1",
            elapsed_seconds=elapsed,
        )

    now = [20.0]
    buf = io.StringIO()
    r = cli.Renderer(out=buf, verbose=True, clock=lambda: now[0])
    r.handle(beat(1, 20.0))
    now[0] = 25.0
    r.handle(beat(2, 5.0))  # < 15s since the last printed beat -> suppressed
    now[0] = 40.0
    r.handle(beat(3, 40.0))
    lines = [ln for ln in buf.getvalue().splitlines() if "working..." in ln]
    assert len(lines) == 2 and lines[-1].endswith("working... 40s")
    assert "thinking" not in buf.getvalue().lower()


def test_readiness_note_maps_real_verification_reasons():
    assert cli.readiness_note(True, "") == "Ready"
    assert cli.readiness_note(False, "Signed in, but not headless execution-ready: ...") == (
        "Not headless-ready"
    )
    assert cli.readiness_note(False, "Authentication required. Please visit <url>") == (
        "Sign-in required"
    )
    assert cli.readiness_note(False, "weird") == "Not ready"


def test_agents_table_shows_provider_and_model():
    from app.adapters.connection import (
        AuthenticationStatus,
        ConnectionStatus,
        InstallationStatus,
    )
    from app.services.agent_availability import AgentAvailability

    item = AgentAvailability(
        agent_type="codex",
        display_name="Codex",
        enabled=True,
        available=True,
        registered=True,
        execution_mode="local_cli",
        reason="",
        installation_status=InstallationStatus.INSTALLED,
        authentication_status=AuthenticationStatus.AUTHENTICATED,
        connection_status=ConnectionStatus.CONNECTED,
        version=None,
        last_checked_at=None,
    )
    buf = io.StringIO()
    cli._print_agent_table([item], buf, {"codex": ModelInfo("cfg-model", "runtime_config")})
    assert "Provider: OpenAI" in buf.getvalue() and "Model: cfg-model" in buf.getvalue()
    _ = SimpleNamespace  # keep import used


def test_very_long_task_titles_are_truncated_for_display_only():
    long_title = "Create fizzbuzz " + "x" * 200
    r = cli.Renderer(out=io.StringIO(), verbose=True, titles={"T1": long_title})
    shown = r._name("T1")
    assert shown.startswith("T1 · Create fizzbuzz") and shown.endswith("...")
    assert len(shown) <= len("T1 · ") + cli.MAX_TITLE_CHARS
    assert r.titles["T1"] == long_title  # data untouched
