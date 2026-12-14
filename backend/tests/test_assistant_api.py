"""Assistant HTTP surface, request auth, agent status and cancellation."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.adapters.cancellation import (
    CancelScope,
    ExecutionCancelledError,
    current_scope,
    enter_scope,
)
from app.adapters.process_runner import _run_bounded
from app.assistant import agents as agents_module
from app.assistant.agents import AgentStatus, AgentStatusService
from app.assistant.auth import install_token_auth
from app.assistant.routes import register_assistant


def _status(agent_id: str, state: str = "ready") -> AgentStatus:
    return AgentStatus(
        id=agent_id,
        label="Claude Code" if agent_id == "claude_code" else "Codex",
        state=state,  # type: ignore[arg-type]
        detail="Signed in" if state == "ready" else "Not signed in",
        installed=state != "not_installed",
        version="1.0.0",
        executable=f"/bin/{agent_id}",
        authenticated=state == "ready",
    )


class FakeStatusService:
    def __init__(self, *statuses: AgentStatus) -> None:
        self._statuses = list(statuses)
        self.refreshed = False

    def statuses(self, *, refresh: bool = False) -> list[AgentStatus]:
        self.refreshed = self.refreshed or refresh
        return self._statuses


def _app(token: str | None, service: FakeStatusService) -> FastAPI:
    app = FastAPI()

    @app.get("/api/v1/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    install_token_auth(app, token=token)
    register_assistant(app)
    app.state.assistant_agent_status = service
    return app


async def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


# --- auth ---------------------------------------------------------------------


async def test_token_is_required_except_for_health() -> None:
    app = _app("s3cret", FakeStatusService(_status("claude_code")))
    async with await _client(app) as client:
        assert (await client.get("/api/v1/health")).status_code == 200
        missing = await client.get("/api/v1/assistant/agents")
        assert missing.status_code == 401
        assert missing.json()["error"]["code"] == "UNAUTHORIZED"
        wrong = await client.get(
            "/api/v1/assistant/agents", headers={"Authorization": "Bearer nope"}
        )
        assert wrong.status_code == 401
        ok = await client.get(
            "/api/v1/assistant/agents", headers={"Authorization": "Bearer s3cret"}
        )
        assert ok.status_code == 200


async def test_no_token_configured_means_no_auth_layer() -> None:
    app = _app("", FakeStatusService(_status("codex")))
    async with await _client(app) as client:
        assert (await client.get("/api/v1/assistant/agents")).status_code == 200


# --- routes -------------------------------------------------------------------


async def test_agents_endpoint_reports_real_state_without_executable_paths() -> None:
    service = FakeStatusService(_status("claude_code"), _status("codex", "signed_out"))
    async with await _client(_app(None, service)) as client:
        body = (await client.get("/api/v1/assistant/agents?refresh=true")).json()
    assert [a["state"] for a in body["agents"]] == ["ready", "signed_out"]
    assert all("executable" not in a for a in body["agents"])
    assert service.refreshed


async def test_preflight_endpoint(tmp_path: Path) -> None:
    async with await _client(_app(None, FakeStatusService())) as client:
        res = await client.post(
            "/api/v1/assistant/workspace/preflight", json={"workspace_root": str(tmp_path)}
        )
    assert res.json()["state"] == "not_git"
    assert res.json()["action"] == "init_git"


async def test_run_refused_for_non_git_workspace(tmp_path: Path) -> None:
    async with await _client(_app(None, FakeStatusService(_status("codex")))) as client:
        res = await client.post(
            "/api/v1/assistant/runs", json={"goal": "do it", "workspace_root": str(tmp_path)}
        )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "WORKSPACE_NOT_READY"
    assert not (tmp_path / ".git").exists()


async def test_run_refused_when_no_agent_is_ready(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("a", "utf-8")
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@l",
            "-c",
            "user.name=t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "b",
        ],
        cwd=tmp_path,
        check=True,
    )
    service = FakeStatusService(
        _status("claude_code", "not_installed"), _status("codex", "signed_out")
    )
    async with await _client(_app(None, service)) as client:
        res = await client.post(
            "/api/v1/assistant/runs", json={"goal": "do it", "workspace_root": str(tmp_path)}
        )
        restricted = await client.post(
            "/api/v1/assistant/runs",
            json={"goal": "x", "workspace_root": str(tmp_path), "agents": ["claude_code"]},
        )
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "NO_AGENT_AVAILABLE"
    assert "Neither Claude Code nor Codex is ready" in error["message"]
    assert restricted.json()["error"]["code"] == "NO_AGENT_AVAILABLE"


async def test_run_request_validation() -> None:
    async with await _client(_app(None, FakeStatusService())) as client:
        res = await client.post("/api/v1/assistant/runs", json={"goal": "", "workspace_root": "x"})
        extra = await client.post(
            "/api/v1/assistant/runs", json={"goal": "x", "workspace_root": "x", "shell": "rm -rf /"}
        )
    assert res.status_code == 422
    assert extra.status_code == 422


async def test_apply_branch_rejects_non_keystone_branch(tmp_path: Path) -> None:
    async with await _client(_app(None, FakeStatusService())) as client:
        res = await client.post(
            "/api/v1/assistant/workspace/apply-branch",
            json={"workspace_root": str(tmp_path), "branch": "main"},
        )
    assert res.json() == {"ok": False, "message": "Only KeyStone branches can be applied."}


# --- agent status service -------------------------------------------------------


def test_status_service_caches_and_overlays_runtime_problems(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_discover(agent_id: str) -> AgentStatus:
        calls.append(agent_id)
        return _status(agent_id)

    monkeypatch.setattr(agents_module, "discover_agent", fake_discover)
    service = AgentStatusService(cache_seconds=60)
    assert [s.state for s in service.statuses()] == ["ready", "ready"]
    service.statuses()
    assert len(calls) == 2  # cached

    event = SimpleNamespace(
        event_type=SimpleNamespace(value="agent.health_changed"),
        agent_id="codex",
        status="QUOTA_LIMITED",
    )
    service.observe_event(event)
    codex = service.status("codex")
    assert codex.state == "limited" and codex.action == "retry"
    assert "codex" not in service.executables()

    service.observe_event(
        SimpleNamespace(
            event_type=SimpleNamespace(value="step.completed"), agent_id="codex", status=None
        )
    )
    assert service.status("codex").state == "ready"

    service.observe_event(
        SimpleNamespace(
            event_type=SimpleNamespace(value="agent.health_changed"),
            agent_id="claude_code",
            status="AUTH_REQUIRED",
        )
    )
    claude = service.status("claude_code")
    assert claude.state == "signed_out" and claude.action == "sign_in"
    assert claude.action_command == ["claude", "auth", "login"]
    service.statuses(refresh=True)  # an explicit recheck clears the overlay
    assert service.status("claude_code").state == "ready"


def test_status_detail_is_plain_ascii(monkeypatch: pytest.MonkeyPatch) -> None:
    status = agents_module.discover_agent("codex")
    assert status.detail.isascii()


# --- cancellation ---------------------------------------------------------------


def test_scope_is_context_local_and_checked_before_start() -> None:
    scope = CancelScope("e1")
    assert current_scope() is None
    with enter_scope(scope):
        assert current_scope() is scope
        scope.cancel()
        with pytest.raises(ExecutionCancelledError):
            _run_bounded([sys.executable, "-c", "print(1)"], stdin=subprocess.DEVNULL, timeout=10)
    assert current_scope() is None


def test_cancel_kills_a_running_process_tree() -> None:
    scope = CancelScope("e2")
    errors: list[BaseException] = []
    started = time.monotonic()

    def worker() -> None:
        with enter_scope(scope):
            try:
                _run_bounded(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    stdin=subprocess.DEVNULL,
                    timeout=120,
                )
            except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
                errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    deadline = time.monotonic() + 10
    while not scope._processes and time.monotonic() < deadline:  # noqa: SLF001
        time.sleep(0.05)
    assert scope.cancel() == 1
    thread.join(timeout=20)
    assert not thread.is_alive()
    assert errors and isinstance(errors[0], ExecutionCancelledError)
    assert time.monotonic() - started < 30


def test_register_after_cancel_kills_immediately() -> None:
    scope = CancelScope("e3")
    scope.cancel()
    killed: list[object] = []
    scope.set_killer(killed.append)
    process = object()
    with pytest.raises(ExecutionCancelledError):
        scope.register(process)
    assert killed == [process]
