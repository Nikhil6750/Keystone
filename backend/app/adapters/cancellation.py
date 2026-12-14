"""Execution-scoped cancellation for agent subprocesses.

An orchestration runs its agent CLIs in worker threads
(`asyncio.to_thread`), which cannot be interrupted from the outside. Real
cancellation therefore has to act on the *processes*: every subprocess the
`ProcessRunner` starts while a `CancelScope` is active registers itself with
that scope, and `CancelScope.cancel()` kills each registered process tree and
refuses to start any new one.

The active scope travels through a `ContextVar`. `asyncio.create_task` and
`asyncio.to_thread` both copy the current context, so a scope entered around
`EndToEndOrchestrationService.orchestrate()` reaches every agent thread that
orchestration starts, and nothing else.
"""

from __future__ import annotations

import contextlib
import contextvars
import threading
from collections.abc import Callable, Iterator
from typing import Any

from app.adapters.exceptions import AgentAdapterError


class ExecutionCancelledError(AgentAdapterError):
    """Raised when a process would start, or was killed, inside a cancelled scope.
    Not retryable: a cancelled execution must never schedule more work."""

    def __init__(self, message: str) -> None:
        super().__init__(message, error_code="EXECUTION_CANCELLED", retryable=False)


class CancelScope:
    """Tracks live subprocesses for one execution and kills them on cancel."""

    def __init__(self, execution_id: str) -> None:
        self.execution_id = execution_id
        self._lock = threading.Lock()
        self._processes: dict[int, Any] = {}
        self._cancelled = False
        self._killer: Callable[[Any], None] | None = None

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def set_killer(self, killer: Callable[[Any], None]) -> None:
        self._killer = killer

    def register(self, process: Any) -> None:
        """Track `process`. If the scope is already cancelled the process is
        killed immediately and `ExecutionCancelledError` is raised."""
        with self._lock:
            if not self._cancelled:
                self._processes[id(process)] = process
                return
        self._kill(process)
        raise ExecutionCancelledError("execution was cancelled")

    def unregister(self, process: Any) -> None:
        with self._lock:
            self._processes.pop(id(process), None)

    def check(self) -> None:
        if self._cancelled:
            raise ExecutionCancelledError("execution was cancelled")

    def cancel(self) -> int:
        """Mark the scope cancelled and kill every live process tree.
        Returns how many processes were signalled."""
        with self._lock:
            self._cancelled = True
            live = list(self._processes.values())
            self._processes.clear()
        for process in live:
            self._kill(process)
        return len(live)

    def _kill(self, process: Any) -> None:
        if self._killer is not None:
            with contextlib.suppress(Exception):
                self._killer(process)
            return
        with contextlib.suppress(Exception):
            process.kill()


_current_scope: contextvars.ContextVar[CancelScope | None] = contextvars.ContextVar(
    "keystone_cancel_scope", default=None
)


def current_scope() -> CancelScope | None:
    return _current_scope.get()


@contextlib.contextmanager
def enter_scope(scope: CancelScope) -> Iterator[CancelScope]:
    token = _current_scope.set(scope)
    try:
        yield scope
    finally:
        _current_scope.reset(token)


__all__ = ["CancelScope", "ExecutionCancelledError", "current_scope", "enter_scope"]
