"""The tool set KeyStone exposes to API-model coding agents, confined to ONE
task worktree.

Every filesystem operation resolves its path and requires the result to be
inside the assigned worktree root (symlinks are resolved first, so a link
pointing out is rejected too). `.git` / `.keystone` are never listed, read,
searched or written.

**Commands are constrained, not sandboxed.** KeyStone has no OS-level sandbox
for spawned processes, so `run_command` is best-effort by design: only an
allowlist of executables runs, with no shell (no pipes, redirection or
chaining), inline-code flags (`python -c`, `node -e`) are refused, and every
path-like argument must resolve inside the worktree. That catches the common
escapes; it cannot stop a script the agent writes and then runs from touching
other files. The security promise of the *file tools* is absolute; the promise
for *commands* is "detectable escapes are rejected". Children run in their own
process tree with a bounded timeout, and are killed on timeout.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.adapters.process_runner import _kill_process_tree  # noqa: PLC2701 - shared helper

_HIDDEN_DIRS = frozenset({".git", ".keystone"})
_SKIP_DIRS = frozenset({"__pycache__", "node_modules", ".venv", "venv", ".pytest_cache"})
_MAX_WRITE_BYTES = 500_000
_MAX_READ_CHARS = 20_000
_MAX_LIST_ENTRIES = 200
_MAX_SEARCH_MATCHES = 50
_MAX_SEARCH_FILE_BYTES = 300_000

_ALLOWED_EXECUTABLES = frozenset({"python", "python3", "py", "pytest", "node", "npm", "git"})
_GIT_READ_SUBCOMMANDS = frozenset({"status", "diff", "log", "show", "ls-files", "rev-parse"})
_NPM_SUBCOMMANDS = frozenset({"test", "run", "install", "ci"})
_INLINE_CODE_FLAGS = frozenset({"-c", "-e", "--eval", "-p", "--print", "-"})
_SHELL_META = re.compile(r"[;|&<>`]|\$\(")

_ENV_KEYS = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE", "PATHEXT", "COMSPEC")


class ToolError(Exception):
    """A refused/failed tool call. The message is safe to hand back to the
    model (fixed text, never a secret or an out-of-worktree path listing)."""


def tool_schemas() -> list[dict[str, Any]]:
    """OpenAI-compatible function definitions for the seven tools."""

    def fn(
        name: str, description: str, properties: dict[str, Any], required: list[str]
    ) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                    "additionalProperties": False,
                },
            },
        }

    path = {"type": "string", "description": "Path relative to the workspace root"}
    return [
        fn(
            "list_files",
            "List files under a directory of the workspace.",
            {"path": {**path, "description": "Directory (default '.')"}},
            [],
        ),
        fn("read_file", "Read a text file from the workspace.", {"path": path}, ["path"]),
        fn(
            "write_file",
            "Create or overwrite a text file in the workspace.",
            {"path": path, "content": {"type": "string", "description": "Full file content"}},
            ["path", "content"],
        ),
        fn(
            "search_files",
            "Search workspace files for a text/regex pattern.",
            {
                "pattern": {"type": "string"},
                "path": {**path, "description": "Directory (default '.')"},
            },
            ["pattern"],
        ),
        fn(
            "run_command",
            "Run one allowed command (python, pytest, node, npm test/run/install, read-only git) "
            "inside the workspace. No shell features (pipes, redirects, &&); no python -c / "
            "node -e -- write a script file instead.",
            {
                "command": {"type": "string"},
                "timeout_seconds": {
                    "type": "integer",
                    "description": "Optional, capped by KeyStone",
                },
            },
            ["command"],
        ),
        fn(
            "run_tests",
            "Run the project's tests (auto-detects unittest, pytest or npm test) "
            "or a given test command.",
            {"command": {"type": "string", "description": "Optional explicit test command"}},
            [],
        ),
        fn("git_diff", "Show `git status` and the diff of your changes so far.", {}, []),
    ]


TOOL_NAMES = frozenset(s["function"]["name"] for s in tool_schemas())


@dataclass(frozen=True)
class SandboxLimits:
    max_output_chars: int = 8_000
    command_timeout_seconds: float = 120.0


class WorkspaceSandbox:
    """Executes tool calls confined to one worktree."""

    def __init__(self, root: str, limits: SandboxLimits | None = None) -> None:
        resolved = Path(root).resolve()
        if not resolved.is_dir():
            raise ToolError("workspace is not a directory")
        self.root = resolved
        self.limits = limits or SandboxLimits()

    # -- confinement ----------------------------------------------------------------

    def resolve(self, raw: object) -> Path:
        """`raw` -> absolute path guaranteed to be inside the worktree."""
        if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
            raise ToolError("path must be a non-empty string")
        candidate = Path(raw)
        candidate = candidate if candidate.is_absolute() else self.root / candidate
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            raise ToolError("path could not be resolved") from None
        if resolved != self.root and self.root not in resolved.parents:
            raise ToolError("path is outside the task workspace and was refused")
        rel_parts = resolved.relative_to(self.root).parts
        if any(part in _HIDDEN_DIRS for part in rel_parts):
            raise ToolError("that location is not accessible")
        return resolved

    def _rel(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix() or "."

    def _bound(self, text: str) -> str:
        limit = self.limits.max_output_chars
        return text if len(text) <= limit else text[:limit] + "\n... [output truncated]"

    # -- dispatch -------------------------------------------------------------------

    def execute(self, name: str, arguments: dict[str, Any]) -> str:
        if name not in TOOL_NAMES:
            raise ToolError(f"unknown tool '{name}'")
        handler = getattr(self, f"tool_{name}")
        return self._bound(handler(**self._checked(name, arguments)))

    @staticmethod
    def _checked(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        schema = next(s for s in tool_schemas() if s["function"]["name"] == name)
        params = schema["function"]["parameters"]
        allowed = set(params["properties"])
        unexpected = set(arguments) - allowed
        if unexpected:
            raise ToolError(f"unexpected argument(s): {', '.join(sorted(unexpected))}")
        missing = [k for k in params["required"] if k not in arguments]
        if missing:
            raise ToolError(f"missing required argument(s): {', '.join(missing)}")
        return arguments

    # -- file tools -----------------------------------------------------------------

    def tool_list_files(self, path: str = ".") -> str:
        base = self.resolve(path)
        if not base.is_dir():
            raise ToolError("not a directory")
        entries: list[str] = []
        for current, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in _HIDDEN_DIRS | _SKIP_DIRS)
            for f in sorted(files):
                entries.append(self._rel(Path(current) / f))
                if len(entries) >= _MAX_LIST_ENTRIES:
                    return "\n".join(entries) + "\n... [listing truncated]"
        return "\n".join(entries) if entries else "(no files)"

    def tool_read_file(self, path: str) -> str:
        target = self.resolve(path)
        if not target.is_file():
            raise ToolError("file not found")
        data = target.read_bytes()
        text = data.decode("utf-8", errors="replace")
        if len(text) > _MAX_READ_CHARS:
            return text[:_MAX_READ_CHARS] + "\n... [file truncated]"
        return text

    def tool_write_file(self, path: str, content: str) -> str:
        if not isinstance(content, str):
            raise ToolError("content must be a string")
        encoded = content.encode("utf-8")
        if len(encoded) > _MAX_WRITE_BYTES:
            raise ToolError(f"content exceeds {_MAX_WRITE_BYTES} bytes")
        target = self.resolve(path)
        if target == self.root or target.is_dir():
            raise ToolError("path is a directory")
        target.parent.mkdir(parents=True, exist_ok=True)
        # `mkdir` could in theory follow a racing symlink: re-check.
        self.resolve(str(target))
        target.write_bytes(encoded)
        return f"wrote {self._rel(target)} ({len(encoded)} bytes)"

    def tool_search_files(self, pattern: str, path: str = ".") -> str:
        base = self.resolve(path)
        try:
            regex = re.compile(pattern)
        except re.error:
            regex = re.compile(re.escape(pattern))
        matches: list[str] = []
        for current, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in _HIDDEN_DIRS | _SKIP_DIRS)
            for f in sorted(files):
                file_path = Path(current) / f
                try:
                    if file_path.stat().st_size > _MAX_SEARCH_FILE_BYTES:
                        continue
                    lines = file_path.read_text(encoding="utf-8").splitlines()
                except (OSError, UnicodeDecodeError):
                    continue
                for number, line in enumerate(lines, start=1):
                    if regex.search(line):
                        matches.append(f"{self._rel(file_path)}:{number}: {line[:200]}")
                        if len(matches) >= _MAX_SEARCH_MATCHES:
                            return "\n".join(matches) + "\n... [more matches omitted]"
        return "\n".join(matches) if matches else "(no matches)"

    # -- commands -------------------------------------------------------------------

    def _parse_command(self, command: object) -> list[str]:
        if not isinstance(command, str) or not command.strip():
            raise ToolError("command must be a non-empty string")
        if _SHELL_META.search(command):
            raise ToolError(
                "shell operators (; | & < > backticks $()) are not allowed; run one plain command"
            )
        try:
            tokens = shlex.split(command, posix=os.name != "nt")
        except ValueError:
            raise ToolError("command could not be parsed") from None
        tokens = [t[1:-1] if len(t) > 1 and t[0] == t[-1] and t[0] in "\"'" else t for t in tokens]
        if not tokens:
            raise ToolError("empty command")
        exe = Path(tokens[0]).name.lower()
        exe = exe[:-4] if exe.endswith(".exe") else exe
        exe = exe[:-4] if exe.endswith(".cmd") else exe
        if exe not in _ALLOWED_EXECUTABLES:
            raise ToolError(
                f"'{exe}' is not an allowed command (allowed: "
                f"{', '.join(sorted(_ALLOWED_EXECUTABLES))})"
            )
        args = tokens[1:]
        if any(a in _INLINE_CODE_FLAGS for a in args) and exe in {
            "python",
            "python3",
            "py",
            "node",
        }:
            raise ToolError("inline code (-c / -e) is not allowed; write a script file and run it")
        if exe == "git" and (not args or args[0] not in _GIT_READ_SUBCOMMANDS):
            raise ToolError("only read-only git commands are allowed: status, diff, log, show")
        if exe == "npm" and (not args or args[0] not in _NPM_SUBCOMMANDS):
            raise ToolError("npm is limited to: test, run, install, ci")
        for arg in args:
            self._check_path_like(arg)
        return [exe, *args]

    def _check_path_like(self, arg: str) -> None:
        value = arg.split("=", 1)[1] if arg.startswith("-") and "=" in arg else arg
        if arg.startswith("-") and "=" not in arg:
            return
        looks_like_path = (
            "/" in value
            or "\\" in value
            or value.startswith(("..", "~"))
            or re.match(r"^[A-Za-z]:", value) is not None
        )
        if not looks_like_path:
            return
        if value.startswith("~"):
            raise ToolError("paths outside the task workspace are not allowed")
        candidate = Path(value)
        candidate = candidate if candidate.is_absolute() else self.root / candidate
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            raise ToolError("a path argument could not be resolved") from None
        if resolved != self.root and self.root not in resolved.parents:
            raise ToolError("a path argument is outside the task workspace and was refused")

    def _run(self, argv: list[str], timeout: float | None) -> str:
        resolved_exe = shutil.which(argv[0])
        if resolved_exe is None:
            raise ToolError(f"'{argv[0]}' is not installed")
        limit = min(
            float(timeout) if timeout and timeout > 0 else self.limits.command_timeout_seconds,
            self.limits.command_timeout_seconds,
        )
        env = {k: os.environ[k] for k in _ENV_KEYS if k in os.environ}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        process = subprocess.Popen(  # noqa: S603 - allowlisted argv, shell=False
            [resolved_exe, *argv[1:]],
            cwd=str(self.root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if os.name == "nt"
            else 0,
            start_new_session=os.name != "nt",
        )
        try:
            output, _ = process.communicate(timeout=limit)
        except subprocess.TimeoutExpired:
            _kill_process_tree(process)
            with contextlib.suppress(Exception):
                process.communicate(timeout=10)
            raise ToolError(f"command timed out after {limit:.0f}s and was killed") from None
        return f"exit code {process.returncode}\n{output}"

    def tool_run_command(self, command: str, timeout_seconds: int | None = None) -> str:
        return self._run(self._parse_command(command), timeout_seconds)

    def tool_run_tests(self, command: str | None = None) -> str:
        if command:
            return self._run(self._parse_command(command), None)
        if (self.root / "package.json").is_file() and not any(self.root.glob("test_*.py")):
            return self._run(["npm", "test"], None)
        if (self.root / "pytest.ini").is_file() or (self.root / "conftest.py").is_file():
            return self._run(["python", "-m", "pytest", "-q"], None)
        return self._run(["python", "-m", "unittest", "discover", "-v"], None)

    def tool_git_diff(self) -> str:
        status = self._run(["git", "status", "--short"], 30)
        diff = self._run(["git", "diff", "HEAD"], 30)
        return f"{status}\n{diff}"


__all__ = ["TOOL_NAMES", "SandboxLimits", "ToolError", "WorkspaceSandbox", "tool_schemas"]
