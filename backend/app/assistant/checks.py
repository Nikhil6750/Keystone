"""Project checks KeyStone runs itself on an integrated result.

Commands come only from the project's own manifests (package.json scripts,
the presence of Python tests, Cargo.toml, go.mod) -- never from a planner or
agent response. A package.json script whose definition an agent changed (it
differs from the user's own working tree) is not run automatically: running
it would execute a command an agent wrote, outside that agent's sandbox.
The assistant server runs these commands in an OS sandbox rooted in the
integration candidate, through the shared cancellable process runner.

Dependencies: a git worktree has no `node_modules`. When the canonical
workspace has a git-ignored `node_modules`, a directory junction/symlink to
it is created inside the candidate for the duration of the checks and
removed afterwards (only the link itself, never its target).
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from app.adapters.cancellation import ExecutionCancelledError
from app.adapters.process_runner import _restricted_environment, _run_bounded
from app.engine.orchestration.models import IntegrationCheckResult

CHECK_TIMEOUT_SECONDS = 300.0
OUTPUT_TAIL_CHARACTERS = 4000
_NPM_PLACEHOLDER_TEST = "no test specified"
_URL_RE = re.compile(r"https?://\S+")
_SECRETISH_RE = re.compile(
    r"(?i)\b((?:api[_-]?key|token|secret|password|authorization)\s*[=:]\s*)\S+"
)

__all__ = ["ProjectCheck", "detect_checks", "run_checks", "redact"]


@dataclass(frozen=True)
class ProjectCheck:
    name: str
    argv: tuple[str, ...]
    # Set when the command's definition was changed by an agent: reported,
    # never executed.
    blocked_reason: str | None = None

    @property
    def display(self) -> str:
        return " ".join(self.argv)


def redact(text: str) -> str:
    text = _URL_RE.sub("<url>", text)
    return _SECRETISH_RE.sub(r"\1<redacted>", text)


def _package_runner(root: Path) -> str:
    if (root / "pnpm-lock.yaml").exists():
        return "pnpm"
    if (root / "yarn.lock").exists():
        return "yarn"
    return "npm"


def _scripts(root: Path) -> dict[str, object] | None:
    manifest = root / "package.json"
    if not manifest.is_file():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    scripts = data.get("scripts") if isinstance(data, dict) else None
    return scripts if isinstance(scripts, dict) else None


def _node_checks(root: Path, canonical: Path) -> list[ProjectCheck]:
    scripts = _scripts(root)
    if scripts is None:
        return []
    trusted = scripts if canonical == root else (_scripts(canonical) or {})
    runner = _package_runner(root)
    checks: list[ProjectCheck] = []
    for name in ("typecheck", "type-check", "lint", "test", "build"):
        script = scripts.get(name)
        if not isinstance(script, str) or not script.strip():
            continue
        if name == "test" and _NPM_PLACEHOLDER_TEST in script:
            continue
        if name == "type-check" and "typecheck" in scripts:
            continue
        blocked = None
        if trusted.get(name) != script or any(
            scripts.get(hook) != trusted.get(hook) for hook in (f"pre{name}", f"post{name}")
        ):
            blocked = (
                "not run automatically: this script was added or changed during the run, "
                "so it is a command an agent wrote. Review it, then run it yourself"
            )
        checks.append(ProjectCheck(name=name, argv=(runner, "run", name), blocked_reason=blocked))
    return checks


def _has_python_tests(root: Path) -> bool:
    skip = {".git", ".keystone", "node_modules", ".venv", "venv", "__pycache__", "dist", "build"}
    for _current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in skip]
        for name in files:
            if name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")):
                return True
    return False


def _python_for(canonical_root: Path) -> str:
    for candidate in (
        canonical_root / ".venv" / "Scripts" / "python.exe",
        canonical_root / ".venv" / "bin" / "python",
        canonical_root / "venv" / "Scripts" / "python.exe",
        canonical_root / "venv" / "bin" / "python",
    ):
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def _python_has_pytest(python: str) -> bool:
    executable = Path(python)
    if executable == Path(sys.executable):
        return importlib.util.find_spec("pytest") is not None
    env_root = executable.parent.parent
    if (env_root / "pyvenv.cfg").is_file():
        site_paths = [
            env_root / "Lib" / "site-packages",
            *env_root.glob("lib/python*/site-packages"),
        ]
        return any((site / "pytest" / "__init__.py").is_file() for site in site_paths)
    return False


def detect_checks(root: str, canonical_root: str | None = None) -> list[ProjectCheck]:
    """Checks applicable to the project at `root` (the candidate worktree)."""
    base = Path(root)
    canonical = Path(canonical_root or root)
    checks = _node_checks(base, canonical)
    if _has_python_tests(base):
        python = _python_for(canonical)
        if _python_has_pytest(python):
            checks.append(ProjectCheck("pytest", (python, "-m", "pytest", "-q")))
        else:
            checks.append(ProjectCheck("unittest", (python, "-m", "unittest", "discover", "-q")))
    if (base / "Cargo.toml").is_file() and shutil.which("cargo"):
        checks.append(ProjectCheck("cargo test", ("cargo", "test", "--quiet")))
    if (base / "go.mod").is_file() and shutil.which("go"):
        checks.append(ProjectCheck("go test", ("go", "test", "./...")))
    return checks


def _link_dependencies(root: Path, canonical: Path) -> Path | None:
    """Expose canonical `node_modules` inside the candidate (link only)."""
    source = canonical / "node_modules"
    target = root / "node_modules"
    if not source.is_dir() or target.exists() or not (root / "package.json").is_file():
        return None
    ignored = subprocess.run(  # noqa: S603 - fixed argv
        ["git", "check-ignore", "-q", "node_modules"],  # noqa: S607
        cwd=str(root),
        capture_output=True,
        timeout=30,
        check=False,
    )
    if ignored.returncode != 0:
        return None  # never risk committing a link the project would track
    try:
        if os.name == "nt":
            made = subprocess.run(  # noqa: S603 - fixed argv
                ["cmd", "/c", "mklink", "/J", str(target), str(source)],  # noqa: S607
                capture_output=True,
                timeout=30,
                check=False,
            )
            return target if made.returncode == 0 else None
        target.symlink_to(source, target_is_directory=True)
        return target
    except OSError:
        return None


def _unlink_dependencies(link: Path | None) -> None:
    if link is None:
        return
    with contextlib.suppress(OSError):
        if os.name == "nt":
            os.rmdir(link)  # removes the junction itself, never its target
        else:
            link.unlink()


def _missing_node_dependencies(root: Path) -> bool:
    manifest = root / "package.json"
    if not manifest.is_file() or (root / "node_modules").exists():
        return False
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(data.get("dependencies") or data.get("devDependencies"))


def _resolve(argv: tuple[str, ...]) -> list[str] | None:
    exe = argv[0]
    resolved = exe if os.path.isabs(exe) else shutil.which(exe)
    return [resolved, *argv[1:]] if resolved else None


def _sandbox_launcher(executable: str) -> str | None:
    resolved = shutil.which(executable)
    if not resolved or os.name != "nt" or Path(resolved).suffix.lower() == ".exe":
        return resolved
    # The npm Windows shim reparses TOML quotes. Its native executable
    # accepts the permission profile as a single argument.
    package = Path(resolved).parent / "node_modules" / "@openai" / "codex"
    return next(
        (
            str(path)
            for path in package.glob("node_modules/@openai/codex-win32-*/vendor/*/bin/codex.exe")
        ),
        None,
    )


def _sandbox_command(launcher: str, root: Path, argv: list[str]) -> list[str]:
    rules = {":root": "read", str(root.resolve()): "write", str(root.resolve() / ".git"): "deny"}
    for name in (".codex", ".claude", ".ssh", ".aws", ".git-credentials", ".npmrc"):
        rules[str(Path.home() / name)] = "deny"
    entries = ",".join(
        f"{json.dumps(p, ensure_ascii=False)}={json.dumps(v)}" for p, v in rules.items()
    )
    profile = f"permissions.keystone-check={{filesystem={{{entries}}},network={{enabled=false}}}}"
    platform = {"darwin": ["macos"], "linux": ["linux"]}.get(sys.platform, [])
    if os.name == "nt" and Path(argv[0]).suffix.lower() in (".cmd", ".bat"):
        argv = [
            sys.executable,
            "-I",
            "-S",
            "-c",
            "import subprocess,sys; raise SystemExit(subprocess.call(sys.argv[1:]))",
            *argv,
        ]
    return [
        launcher,
        "sandbox",
        *platform,
        "--include-managed-config",
        "--permission-profile",
        "keystone-check",
        "-c",
        profile,
        "--",
        *argv,
    ]


def run_checks(
    root: str,
    checks: list[ProjectCheck],
    *,
    canonical_root: str | None = None,
    timeout_seconds: float = CHECK_TIMEOUT_SECONDS,
    sandbox_executable: str | None = None,
) -> list[IntegrationCheckResult]:
    base = Path(root)
    link = _link_dependencies(base, Path(canonical_root or root))
    env = _restricted_environment(
        {"CI": "true", "FORCE_COLOR": "0", "PYTHONDONTWRITEBYTECODE": "1"}
    )
    launcher = _sandbox_launcher(sandbox_executable) if sandbox_executable is not None else None
    results: list[IntegrationCheckResult] = []
    try:
        node_missing = _missing_node_dependencies(base)
        for check in checks:
            if check.blocked_reason:
                results.append(
                    IntegrationCheckResult(
                        name=check.name,
                        command=check.display,
                        status="skipped",
                        output_tail=check.blocked_reason,
                    )
                )
                continue
            is_node = check.argv[0] in ("npm", "pnpm", "yarn")
            if is_node and node_missing:
                results.append(
                    IntegrationCheckResult(
                        name=check.name,
                        command=check.display,
                        status="skipped",
                        output_tail="dependencies are not installed (no node_modules); "
                        "run your package manager's install, then retry",
                    )
                )
                continue
            argv = _resolve(check.argv)
            if argv is None:
                results.append(
                    IntegrationCheckResult(
                        name=check.name,
                        command=check.display,
                        status="skipped",
                        output_tail=f"'{check.argv[0]}' is not installed",
                    )
                )
                continue
            if sandbox_executable is not None:
                if launcher is None:
                    results.append(
                        IntegrationCheckResult(
                            name=check.name,
                            command=check.display,
                            status="error",
                            output_tail=(
                                "A supported Codex CLI is required to run project checks safely."
                            ),
                        )
                    )
                    continue
                argv = _sandbox_command(launcher, base, argv)
            started = time.monotonic()
            try:
                completed = _run_bounded(
                    argv,
                    stdin=subprocess.DEVNULL,
                    timeout=timeout_seconds,
                    cwd=str(base),
                    env=env,
                )
                # Node may try to lstat worktree ancestors that the Windows
                # sandbox cannot traverse for realpath resolution. Keep the
                # same project script and sandbox, then retry using its paths.
                output = (completed.stdout or "") + "\n" + (completed.stderr or "")
                if (
                    launcher is not None
                    and os.name == "nt"
                    and is_node
                    and completed.returncode != 0
                    and "EPERM: operation not permitted, lstat " in output
                    and "at Object.realpathSync" in output
                ):
                    completed = _run_bounded(
                        argv,
                        stdin=subprocess.DEVNULL,
                        timeout=timeout_seconds,
                        cwd=str(base),
                        env={
                            **env,
                            "NODE_OPTIONS": "--preserve-symlinks --preserve-symlinks-main",
                        },
                    )
            except ExecutionCancelledError:
                raise
            except subprocess.TimeoutExpired:
                results.append(
                    IntegrationCheckResult(
                        name=check.name,
                        command=check.display,
                        status="error",
                        duration_seconds=time.monotonic() - started,
                        output_tail=f"timed out after {timeout_seconds:.0f}s",
                    )
                )
                continue
            except OSError as exc:
                results.append(
                    IntegrationCheckResult(
                        name=check.name,
                        command=check.display,
                        status="error",
                        output_tail=f"could not start: {type(exc).__name__}",
                    )
                )
                continue
            output = redact((completed.stdout or "") + "\n" + (completed.stderr or "")).strip()
            sandbox_failed = launcher is not None and any(
                marker in (completed.stderr or "").lower()
                for marker in ("sandbox failed:", "unknown permission profile", "failed to spawn")
            )
            results.append(
                IntegrationCheckResult(
                    name=check.name,
                    command=check.display,
                    status=(
                        "error"
                        if sandbox_failed
                        else ("passed" if completed.returncode == 0 else "failed")
                    ),
                    exit_code=completed.returncode,
                    duration_seconds=round(time.monotonic() - started, 2),
                    output_tail=output[-OUTPUT_TAIL_CHARACTERS:],
                )
            )
    finally:
        _unlink_dependencies(link)
    return results
