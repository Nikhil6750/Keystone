"""Safe, injectable subprocess execution for local CLI agent adapters.

Never uses a shell: arguments are always passed as a list to `subprocess.run`
with `shell=False`. Only trusted, settings-derived executable names and
argument lists reach this layer — workflow payloads never do.
"""

import contextlib
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from typing import Protocol

from app.adapters.exceptions import (
    AgentOutputError,
    AgentProcessError,
    AgentTimeoutError,
    AgentUnavailableError,
)

logger = logging.getLogger(__name__)

_STDERR_LIMIT = 300
_URL_PATTERN = re.compile(r"https?://\S+")
_ERROR_STDOUT_LIMIT = 20000
_INHERITED_ENV_KEYS = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE")
_CLEANUP_RETRY_ATTEMPTS = 5
_CLEANUP_RETRY_BASE_DELAY_SECONDS = 0.1


@dataclass(frozen=True)
class ProcessResult:
    """The outcome of one successfully completed (exit code 0) CLI process."""

    exit_code: int
    stdout: str
    stderr: str


class ProcessRunner(Protocol):
    """Executes one CLI command. Injectable so tests never launch real processes."""

    def run(
        self,
        executable: str,
        arguments: list[str],
        *,
        stdin_text: str | None,
        timeout_seconds: float,
        max_output_characters: int,
        env_overrides: dict[str, str] | None = None,
        cwd: str | None = None,
    ) -> ProcessResult:
        """Run `executable` with `arguments`, returning its result on success.

        `cwd`, when given, must already exist and is used as-is -- never
        created or deleted by this call (the caller, e.g. a real coding
        agent step, owns that directory's lifetime; typically the user's
        own VS Code workspace). `None` (the default -- verification/auth-
        check calls that do no real project work) falls back to a fresh,
        isolated temp directory that this call creates and deletes itself.

        Raises `AgentUnavailableError` if the executable cannot be resolved,
        `AgentTimeoutError` if it exceeds `timeout_seconds`, `AgentProcessError`
        for a non-zero exit or other execution failure, and `AgentOutputError`
        if stdout exceeds `max_output_characters`.
        """
        ...


def _bound_text(text: str, limit: int) -> str:
    """Sanitize and bound diagnostic text (e.g. stderr) before logging or persisting it."""
    # A CLI's auth-required message embeds a full OAuth URL (client id, PKCE
    # challenge); never let one reach logs, events or the terminal.
    stripped = _URL_PATTERN.sub("<url>", text).strip()
    if len(stripped) <= limit:
        return stripped
    return stripped[:limit] + "... [truncated]"


def _cleanup_temp_dir(path: str) -> None:
    """Best-effort removal of one per-call temp working directory.

    Some real provider CLIs (observed with Google Antigravity's `agy.exe` on
    Windows) briefly hold a file handle open inside their working directory
    after `subprocess.run` has already returned — this races an immediate
    `shutil.rmtree` and raises a transient `PermissionError: [WinError 32]`.
    Retried a few times with a short backoff; a final failure is only logged,
    never raised, since a cleanup race must never be mistaken for an
    execution failure and the directory already lives under the OS temp root.
    """
    for attempt in range(_CLEANUP_RETRY_ATTEMPTS):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if attempt == _CLEANUP_RETRY_ATTEMPTS - 1:
                logger.warning(
                    "failed to remove temporary agent working directory after retries path=%s",
                    path,
                )
                return
            time.sleep(_CLEANUP_RETRY_BASE_DELAY_SECONDS * (attempt + 1))


def _kill_process_tree(process: "subprocess.Popen[str]") -> None:
    """Kill `process` *and every descendant*. Killing only the direct child
    leaves grandchildren (e.g. a test server an agent started) holding the
    stdout/stderr pipes open, which makes the parent's read block forever --
    the classic `subprocess.run(timeout=...)` hang on Windows."""
    with contextlib.suppress(Exception):
        if os.name == "nt":
            subprocess.run(  # noqa: S603 - fixed argv, no shell
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],  # noqa: S607
                capture_output=True,
                timeout=15,
                check=False,
            )
        else:
            os.killpg(process.pid, signal.SIGKILL)  # type: ignore[attr-defined,unused-ignore]
    with contextlib.suppress(Exception):
        process.kill()


def _run_bounded(
    command: list[str],
    *,
    input: str | None = None,  # noqa: A002 - mirrors subprocess.run
    stdin: int | None = None,
    timeout: float | None = None,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    shell: bool = False,
    **_ignored: object,
) -> "subprocess.CompletedProcess[str]":
    """`subprocess.run(capture_output=True, text=True)` with a timeout that
    really terminates the whole process tree and never blocks afterwards."""
    from app.adapters.cancellation import ExecutionCancelledError, current_scope

    scope = current_scope()
    if scope is not None:
        scope.check()
    # Own process group (Windows) / session (POSIX) so the tree can be killed.
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
    if os.name == "nt":
        # Agent CLIs are console programs: never flash a console window when
        # the backend itself runs without one (VS Code extension host).
        creationflags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
    process = subprocess.Popen(  # noqa: S603 - argv list, shell=False
        command,
        stdin=subprocess.PIPE if input is not None else stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        env=env,
        shell=shell,
        creationflags=creationflags,
        start_new_session=os.name != "nt",
    )
    if scope is not None:
        scope.set_killer(_kill_process_tree)
        scope.register(process)  # kills + raises if cancelled in the meantime
    try:
        stdout, stderr = process.communicate(input=input, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_tree(process)
        with contextlib.suppress(Exception):
            process.communicate(timeout=10)
        raise
    except BaseException:
        _kill_process_tree(process)
        raise
    finally:
        if scope is not None:
            scope.unregister(process)
    if scope is not None and scope.cancelled:
        # Killed by `CancelScope.cancel()`: never report a killed process's
        # partial output as a normal (or merely failed) result.
        raise ExecutionCancelledError("execution was cancelled")
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def _restricted_environment(overrides: dict[str, str] | None) -> dict[str, str]:
    """A minimal inherited environment plus explicit, trusted overrides.

    Never passes through the full parent environment, so unrelated credentials
    already present in it are not exposed to the child process.
    """
    restricted = {key: os.environ[key] for key in _INHERITED_ENV_KEYS if key in os.environ}
    if overrides:
        restricted.update(overrides)
    return restricted


class SubprocessRunner:
    """The real `ProcessRunner`, backed by `subprocess.run`."""

    def run(
        self,
        executable: str,
        arguments: list[str],
        *,
        stdin_text: str | None,
        timeout_seconds: float,
        max_output_characters: int,
        env_overrides: dict[str, str] | None = None,
        cwd: str | None = None,
    ) -> ProcessResult:
        resolved = shutil.which(executable)
        if resolved is None:
            raise AgentUnavailableError(f"executable '{executable}' could not be resolved on PATH")

        command = [resolved, *arguments]
        env = _restricted_environment(env_overrides)

        # A real, already-validated caller-supplied directory (typically
        # the user's own VS Code workspace) is used as-is and left alone
        # afterward -- only the fallback temp directory this call creates
        # itself is ever cleaned up. Without this, every real coding-agent
        # call ran (and its output vanished) inside a directory nothing
        # could ever inspect afterward.
        work_dir = cwd if cwd is not None else tempfile.mkdtemp(prefix="keystone-agent-")
        owns_work_dir = cwd is None
        try:
            try:
                if stdin_text is not None:
                    completed = _run_bounded(
                        command,
                        input=stdin_text,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=timeout_seconds,
                        cwd=work_dir,
                        env=env,
                        shell=False,
                    )
                else:
                    completed = _run_bounded(
                        command,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=timeout_seconds,
                        cwd=work_dir,
                        env=env,
                        shell=False,
                    )
            except subprocess.TimeoutExpired as exc:
                raise AgentTimeoutError(
                    f"'{executable}' did not complete within {timeout_seconds:.0f}s"
                ) from exc
            except OSError as exc:
                raise AgentProcessError(
                    f"'{executable}' failed to start: {exc.__class__.__name__}"
                ) from exc
        finally:
            if owns_work_dir:
                _cleanup_temp_dir(work_dir)

        stdout = completed.stdout or ""
        stderr = _bound_text(completed.stderr or "", _STDERR_LIMIT)

        if len(stdout) > max_output_characters:
            raise AgentOutputError(
                f"'{executable}' produced output exceeding {max_output_characters} characters"
            )

        if completed.returncode != 0:
            logger.warning(
                "agent adapter process exited non-zero executable=%s exit_code=%s",
                executable,
                completed.returncode,
            )
            raise AgentProcessError(
                f"'{executable}' exited with code {completed.returncode}: {stderr}",
                stdout=stdout[:_ERROR_STDOUT_LIMIT],
            )

        return ProcessResult(exit_code=completed.returncode, stdout=stdout, stderr=stderr)
