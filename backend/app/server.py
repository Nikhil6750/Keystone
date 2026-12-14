"""Entry point the VS Code extension uses to run the local backend.

    python -m app.server [--port 0] [--state-dir DIR]

- Binds only to 127.0.0.1. `--port 0` (default) lets the OS pick a free port,
  which removes port-conflict races entirely; the chosen port is printed on
  stdout as one line: `KEYSTONE_READY {"port": N, "pid": P}`.
- The API token comes from `KEYSTONE_API_TOKEN` in the environment (see
  `app.assistant.auth`).
- Lifetime is tied to the parent: the extension keeps stdin open as a pipe.
  When it closes (VS Code window closed, extension host crashed or
  reloaded), every running agent process is killed and this process exits,
  so no orphaned backend or agent CLI is ever left behind.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import sys
import threading
from collections.abc import Callable
from pathlib import Path


def _prepare_environment(state_dir: Path) -> None:
    """Must run before `app.core.config` is imported (same idea as the CLI)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault(
        "KEYSTONE_DATABASE_URL", f"sqlite:///{(state_dir / 'keystone.db').as_posix()}"
    )
    os.environ["KEYSTONE_ASSISTANT_HEALTH_PATH"] = str(state_dir / "agent-health.json")
    # Only built-in file tools are exposed. The backend runs project checks
    # separately inside its command sandbox.
    os.environ.setdefault(
        "KEYSTONE_CLAUDE_CODE_ARGUMENTS",
        json.dumps(
            [
                "-p",
                "--output-format",
                "json",
                "--permission-mode",
                "acceptEdits",
                "--tools",
                "Read,Glob,Grep,Edit,Write,MultiEdit",
                "--strict-mcp-config",
            ]
        ),
    )
    os.environ.setdefault("KEYSTONE_AGENT_DEFAULT_TIMEOUT_SECONDS", "1200")
    os.environ.setdefault("KEYSTONE_AGENT_MAX_OUTPUT_CHARACTERS", "4000000")
    os.environ.setdefault("KEYSTONE_AGENT_MAX_PROMPT_CHARACTERS", "60000")
    os.environ.setdefault("LOG_LEVEL", "INFO")


def _watch_parent(on_exit: Callable[[], None]) -> None:
    """Exit when the parent closes our stdin pipe.

    The pipe is moved to a private, non-inheritable descriptor and standard
    input is re-pointed at the null device first: on Windows, a child process
    that inherits a pipe handle on which another thread has a pending
    synchronous read blocks inside handle duplication, so every `git`/agent
    subprocess would otherwise stall."""
    private_fd = os.dup(0)
    null_fd = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null_fd, 0)
    os.close(null_fd)
    if hasattr(sys, "__stdin__") and sys.__stdin__ is not None:
        sys.stdin = open(os.devnull, encoding="utf-8")  # noqa: SIM115

    def _run() -> None:
        try:
            with os.fdopen(private_fd, "rb", buffering=0) as pipe:
                while pipe.read(1024):
                    pass
        except (OSError, ValueError):
            pass
        on_exit()

    threading.Thread(target=_run, name="keystone-parent-watch", daemon=True).start()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="keystone-server")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--state-dir", default=str(Path.home() / ".keystone"))
    parser.add_argument(
        "--no-parent-watch", action="store_true", help="do not exit when stdin closes"
    )
    args = parser.parse_args(argv)

    _prepare_environment(Path(args.state_dir))

    import uvicorn

    from app.assistant.auth import TOKEN_ENV
    from app.main import app

    # The authentication middleware has captured the token. Keep it out of
    # subsequent child-process environments, including Git and its filters.
    os.environ.pop(TOKEN_ENV, None)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
    try:
        sock.bind(("127.0.0.1", args.port))
    except OSError as exc:
        print(
            f"KEYSTONE_ERROR {json.dumps({'error': 'bind_failed', 'detail': str(exc)})}", flush=True
        )
        return 3
    sock.listen(128)
    port = sock.getsockname()[1]

    config = uvicorn.Config(
        app, log_level=os.environ.get("LOG_LEVEL", "info").lower(), access_log=False, lifespan="on"
    )
    server = uvicorn.Server(config)

    def _shutdown() -> None:
        logging.getLogger(__name__).info("parent closed; shutting down")
        try:
            coordinator = getattr(app.state, "orchestration_execution_coordinator", None)
            if coordinator is not None:
                coordinator.cancel_all()
        finally:
            server.should_exit = True
            # Hard stop if graceful shutdown stalls.
            threading.Timer(10.0, lambda: os._exit(0)).start()

    if not args.no_parent_watch:
        _watch_parent(_shutdown)

    original_startup = server.startup

    async def _startup(sockets: list[socket.socket] | None = None) -> None:
        await original_startup(sockets=sockets)
        print(f"KEYSTONE_READY {json.dumps({'port': port, 'pid': os.getpid()})}", flush=True)

    server.startup = _startup  # type: ignore[method-assign]
    server.run(sockets=[sock])
    return 0


if __name__ == "__main__":
    sys.exit(main())
