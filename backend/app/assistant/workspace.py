"""Workspace preflight for the assistant: is this folder safe to work on?

KeyStone runs agents in per-task git worktrees and delivers results as
uncommitted working-tree edits, so the folder must be the root of a git
repository with at least one commit. Nothing here changes the repository
except `initialize_repository`, which the extension calls only after the
user explicitly confirms it.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

_GIT_TIMEOUT = 30.0
_MAX_DIRTY_LISTED = 20
_MAX_INITIAL_COMMIT_FILES = 5000


def _git(
    args: list[str], cwd: str, timeout: float = _GIT_TIMEOUT
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv
        ["git", *args],  # noqa: S607
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


@dataclass
class WorkspaceStatus:
    ok: bool
    state: str  # ready | not_found | git_missing | not_git | not_root | no_commits | busy
    message: str
    root: str
    branch: str | None = None
    dirty_files: list[str] = field(default_factory=list)
    dirty_count: int = 0
    action: str | None = None  # init_git | initial_commit | open_root | None
    repository_root: str | None = None

    def to_dict(self) -> dict[str, object]:
        return dict(self.__dict__)


def _same_path(a: str, b: str) -> bool:
    return Path(a).resolve() == Path(b).resolve()


def inspect_workspace(path: str) -> WorkspaceStatus:
    root = str(Path(path).resolve())
    if not Path(root).is_dir():
        return WorkspaceStatus(False, "not_found", "The workspace folder does not exist.", root)
    try:
        top = _git(["rev-parse", "--show-toplevel"], root)
    except (OSError, subprocess.SubprocessError):
        return WorkspaceStatus(
            False,
            "git_missing",
            "Git is not installed or not on PATH. KeyStone needs Git to isolate each agent's "
            "work safely.",
            root,
        )
    if top.returncode != 0:
        return WorkspaceStatus(
            False,
            "not_git",
            "This folder is not a Git repository. KeyStone runs each agent in an isolated Git "
            "worktree so they can never overwrite each other or your files, so it needs Git "
            "here first.",
            root,
            action="init_git",
        )
    repo_root = top.stdout.strip()
    if not _same_path(repo_root, root):
        return WorkspaceStatus(
            False,
            "not_root",
            "Open the repository's root folder to use KeyStone (this folder is inside a larger "
            "repository).",
            root,
            action="open_root",
            repository_root=str(Path(repo_root).resolve()),
        )
    if _git(["rev-parse", "--verify", "HEAD"], root).returncode != 0:
        return WorkspaceStatus(
            False,
            "no_commits",
            "This repository has no commits yet. KeyStone needs a first commit as the baseline "
            "it isolates agent work from.",
            root,
            action="initial_commit",
        )
    git_dir = _git(["rev-parse", "--git-dir"], root).stdout.strip()
    git_path = Path(root) / git_dir if git_dir else Path(root) / ".git"
    for marker in ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD"):
        if (git_path / marker).exists():
            return WorkspaceStatus(
                False,
                "busy",
                "A merge, rebase or cherry-pick is in progress. Finish or abort it first.",
                root,
            )
    branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], root).stdout.strip() or None
    porcelain = _git(["status", "--porcelain", "-z", "--untracked-files=normal"], root)
    entries = [e for e in porcelain.stdout.split("\0") if e]
    dirty = [e[3:] for e in entries if len(e) > 3 and not e[3:].startswith(".keystone")]
    message = "Ready."
    if dirty:
        message = (
            f"You have {len(dirty)} uncommitted change(s). They are left untouched: agents "
            "work on isolated copies (which include your uncommitted edits), and results are "
            "applied only to files you have not changed during the run."
        )
    return WorkspaceStatus(
        True,
        "ready",
        message,
        root,
        branch=branch,
        dirty_files=dirty[:_MAX_DIRTY_LISTED],
        dirty_count=len(dirty),
    )


def initialize_repository(path: str, *, initial_commit: bool) -> WorkspaceStatus:
    """User-confirmed only: `git init` (if needed) and, if requested, one
    initial commit of the files Git would track (respecting .gitignore)."""
    root = str(Path(path).resolve())
    status = inspect_workspace(root)
    if status.state == "not_git":
        result = _git(["init"], root)
        if result.returncode != 0:
            return WorkspaceStatus(False, "not_git", "git init failed.", root)
        status = inspect_workspace(root)
    if status.state == "no_commits" and initial_commit:
        listed = _git(["ls-files", "--others", "--exclude-standard", "-z"], root)
        count = len([e for e in listed.stdout.split("\0") if e])
        if count > _MAX_INITIAL_COMMIT_FILES:
            return WorkspaceStatus(
                False,
                "no_commits",
                f"{count} files would be committed. Add a .gitignore (for example for "
                "node_modules or build output) and try again.",
                root,
                action="initial_commit",
            )
        _git(["add", "-A"], root, timeout=120)
        commit = _git(
            [
                "-c",
                "user.email=keystone@localhost",
                "-c",
                "user.name=KeyStone",
                "commit",
                "--allow-empty",
                "-m",
                "Initial commit",
            ],
            root,
            timeout=120,
        )
        if commit.returncode != 0:
            return WorkspaceStatus(
                False,
                "no_commits",
                "Creating the initial commit failed.",
                root,
                action="initial_commit",
            )
        status = inspect_workspace(root)
    return status


def apply_branch_to_working_tree(path: str, branch: str) -> tuple[bool, str]:
    """User-confirmed recovery action: write a preserved KeyStone branch's
    changes (relative to its fork point from HEAD) into the working tree as
    uncommitted edits. `git apply` is atomic: on any conflict nothing is
    written."""
    root = str(Path(path).resolve())
    if not branch.startswith("keystone/"):
        return False, "Only KeyStone branches can be applied."
    if _git(["rev-parse", "--verify", "--quiet", branch], root).returncode != 0:
        return False, f"Branch {branch} no longer exists."
    base = _git(["merge-base", "HEAD", branch], root)
    if base.returncode != 0:
        return False, "Could not find where the branch started."
    diff = subprocess.run(  # noqa: S603 - fixed argv
        ["git", "diff", "--binary", base.stdout.strip(), branch, "--", ".", ":(exclude).keystone"],  # noqa: S607
        cwd=root,
        capture_output=True,
        timeout=_GIT_TIMEOUT,
        check=False,
    )
    if diff.returncode != 0:
        return False, "Could not compute the branch's changes."
    if not diff.stdout.strip():
        return True, "The branch has no changes to apply."
    applied = subprocess.run(  # noqa: S603 - fixed argv
        ["git", "apply", "--whitespace=nowarn", "-"],  # noqa: S607
        cwd=root,
        input=diff.stdout,
        capture_output=True,
        timeout=_GIT_TIMEOUT,
        check=False,
    )
    if applied.returncode != 0:
        detail = applied.stderr.decode("utf-8", "replace").strip().splitlines()[:3]
        return False, "Nothing was applied: " + " ".join(detail)
    return True, "Changes applied to your working tree (not committed)."


__all__ = [
    "WorkspaceStatus",
    "apply_branch_to_working_tree",
    "initialize_repository",
    "inspect_workspace",
]
