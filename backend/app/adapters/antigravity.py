"""Local CLI adapter for the installed `agy` (Google Antigravity) command.

Canonical type `antigravity`, executable `agy` — a separate, Gemini-*powered*
local coding agent, distinct from the standalone Gemini CLI (`gemini`). Uses
whatever authenticated session the locally installed CLI already has — no
API key, no stored credentials, no HTTP calls, no keyring read, and no
`/logout` is ever invoked. Always invokes headless mode (`-p <prompt>`) —
never the interactive TUI — from a backend request.

Live-verified against `agy.exe` 1.1.10, which returns plain text for this
invocation. There is no documented, safe, dedicated authentication-status
command for this CLI, so
`check_authentication` always reports `unknown`; only `verify_connection`
(a real headless call) can positively confirm authentication.
"""

import shutil
import tempfile
from pathlib import Path

from app.adapters.connection import ConnectionStatus, new_verification_token
from app.adapters.exceptions import AgentAdapterError
from app.adapters.local_cli import LocalCLIAdapter

# Live-observed (agy 1.1.13): a headless `-p` run cannot prompt for the
# "command" permission, so any shell command is auto-denied ("permission
# check failed for command ...") unless the user pre-authorised it in agy's
# settings.json (`permissions.allow`) or opts into `--dangerously-skip-
# permissions`. Answering a trivial prompt therefore does NOT mean the
# runtime can do coding work -- so readiness is proven with a real tool call
# whose *effect* (a file in the assigned directory) is checked directly. Also
# observed: without `--add-dir`, agy runs tools in its own scratch directory,
# not the process cwd.
_NOT_EXECUTION_READY = (
    "Signed in, but not headless execution-ready: agy cannot prompt for approval "
    "(commands are auto-denied) and/or does not run tools in the assigned task "
    "directory. It is excluded from autonomous execution. Enabling it safely "
    "requires an explicit, user-made agy permission/workspace configuration."
)


class AntigravityAdapter(LocalCLIAdapter):
    """Executes workflow steps through the shared local-CLI argv boundary."""

    def verify_connection(self) -> tuple[ConnectionStatus, str]:
        """Basic headless check, then an *execution-readiness* probe: the
        agent must actually run a shell command in a throwaway directory and
        the resulting file is checked directly (never the agent's claim)."""
        status, reason = super().verify_connection()
        if status is not ConnectionStatus.CONNECTED:
            return status, reason

        token = new_verification_token(self._profile.agent_type)
        probe_dir = tempfile.mkdtemp(prefix="keystone-agy-probe-")
        try:
            prompt = (
                "Run exactly this shell command, then reply DONE: "
                f"python -c \"open('keystone_probe.txt','w').write('{token}')\""
            )
            try:
                self._build_result(self._run_process(prompt, cwd=probe_dir))
            except AgentAdapterError:
                return ConnectionStatus.VERIFICATION_FAILED, _NOT_EXECUTION_READY
            probe_file = Path(probe_dir) / "keystone_probe.txt"
            if probe_file.is_file() and probe_file.read_text(errors="replace").strip() == token:
                return (
                    ConnectionStatus.CONNECTED,
                    "Verified: headless prompt and a real shell command in an isolated directory",
                )
            return ConnectionStatus.VERIFICATION_FAILED, _NOT_EXECUTION_READY
        finally:
            shutil.rmtree(probe_dir, ignore_errors=True)
