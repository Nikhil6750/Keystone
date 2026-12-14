"""Assistant delivery: agent work reaches the user's folder only as
uncommitted working-tree edits, all-or-nothing, and never over a file the
user changed during the run. Real git, temporary repositories."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

from app.engine.orchestration.worktree import TaskWorkspaceCoordinator

GIT_ID = ["-c", "user.email=test@localhost", "-c", "user.name=Test"]


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *GIT_ID, *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout


def _repo(root: Path, **files: str) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "baseline")


def _coord(root: Path, execution_id: str = "run1") -> TaskWorkspaceCoordinator:
    return TaskWorkspaceCoordinator(str(root), execution_id, allow_repository_init=False)


def _task_writes(coord: TaskWorkspaceCoordinator, key: str, **files: str | None) -> None:
    workspace = Path(coord.workspace_for(key))
    for name, content in files.items():
        path = workspace / name
        if content is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    outcome = coord.integrate(key)
    assert outcome.status == "integrated", outcome


def test_parallel_task_results_are_applied_as_uncommitted_edits(tmp_path: Path) -> None:
    _repo(tmp_path, **{"a.txt": "a\n", "b.txt": "b\n", "gone.txt": "x\n"})
    head = _git(tmp_path, "rev-parse", "HEAD").strip()
    coord = _coord(tmp_path)
    _task_writes(coord, "T1", **{"a.txt": "A from claude\n", "src/new.ts": "export {}\n"})
    _task_writes(coord, "T2", **{"b.txt": "B from codex\n", "gone.txt": None})

    final = coord.finalize(succeeded=True, mode="working_tree")

    assert final.merged_to_canonical is True
    assert sorted(final.files_applied) == ["a.txt", "b.txt", "gone.txt", "src/new.ts"]
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "A from claude\n"
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "B from codex\n"
    assert (tmp_path / "src/new.ts").exists()
    assert not (tmp_path / "gone.txt").exists()
    # Nothing was committed to the user's branch; no KeyStone branches remain.
    assert _git(tmp_path, "rev-parse", "HEAD").strip() == head
    assert _git(tmp_path, "branch", "--list", "keystone/*").strip() == ""
    assert final.preserved_branch is None
    status = _git(tmp_path, "status", "--porcelain")
    assert " M a.txt" in status and "?? src/" in status
    assert ".keystone" not in status  # excluded locally via .git/info/exclude


def test_user_edit_during_run_blocks_delivery_and_preserves_both(tmp_path: Path) -> None:
    _repo(tmp_path, **{"a.txt": "a\n", "b.txt": "b\n"})
    coord = _coord(tmp_path)
    _task_writes(coord, "T1", **{"a.txt": "agent version\n", "b.txt": "agent b\n"})
    # The user edits a.txt in VS Code while the agents work.
    (tmp_path / "a.txt").write_text("user version\n", encoding="utf-8")

    final = coord.finalize(succeeded=True, mode="working_tree")

    assert final.merged_to_canonical is False
    assert final.files_applied == ()
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "user version\n"
    # All-or-nothing: the non-conflicting file was not written either.
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "b\n"
    assert final.preserved_branch == "keystone/run1/candidate"
    assert "agent version" in _git(tmp_path, "show", f"{final.preserved_branch}:a.txt")
    conflict = [e for e in coord.drain_events() if e.event_type == "integration.conflict"]
    assert conflict


def test_preexisting_uncommitted_user_changes_are_kept(tmp_path: Path) -> None:
    _repo(tmp_path, **{"a.txt": "a\n", "notes.md": "n\n"})
    (tmp_path / "notes.md").write_text("my uncommitted notes\n", encoding="utf-8")
    (tmp_path / "scratch.txt").write_text("untracked\n", encoding="utf-8")
    coord = _coord(tmp_path)
    workspace = Path(coord.workspace_for("T1"))
    # The isolated copy includes the user's uncommitted edits.
    assert (workspace / "notes.md").read_text(encoding="utf-8") == "my uncommitted notes\n"
    (workspace / "a.txt").write_text("changed\n", encoding="utf-8")
    assert coord.integrate("T1").status == "integrated"
    assert coord.meaningful_changes("T1", ("a.txt", "scratch.txt")) == ["a.txt"]

    final = coord.finalize(succeeded=True, mode="working_tree")

    assert final.files_applied == ("a.txt",)
    assert (tmp_path / "notes.md").read_text(encoding="utf-8") == "my uncommitted notes\n"
    assert (tmp_path / "scratch.txt").read_text(encoding="utf-8") == "untracked\n"


def test_failed_run_writes_nothing_and_preserves_the_work(tmp_path: Path) -> None:
    _repo(tmp_path, **{"a.txt": "a\n"})
    coord = _coord(tmp_path)
    _task_writes(coord, "T1", **{"a.txt": "half done\n"})

    final = coord.finalize(succeeded=False, mode="working_tree")

    assert final.merged_to_canonical is False
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "a\n"
    assert final.preserved_branch == "keystone/run1/candidate"
    assert not (tmp_path / ".keystone" / "worktrees" / "run1").exists()


def test_delivery_rolls_back_if_a_later_file_cannot_be_replaced(tmp_path: Path) -> None:
    _repo(tmp_path, **{"a.txt": "a\n", "b.txt": "b\n"})
    coord = _coord(tmp_path)
    _task_writes(coord, "T1", **{"a.txt": "new a\n", "b.txt": "new b\n"})

    from os import replace

    def replace_with_failure(source: Path, target: Path) -> None:
        if target.name == "b.txt":
            raise PermissionError("fixture locked b.txt")
        replace(source, target)

    with patch("app.engine.orchestration.worktree.os.replace", side_effect=replace_with_failure):
        final = coord.finalize(succeeded=True, mode="working_tree")

    assert not final.merged_to_canonical
    assert final.files_applied == ()
    assert final.preserved_branch == "keystone/run1/candidate"
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "a\n"
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "b\n"


def test_no_changes_leaves_no_branch(tmp_path: Path) -> None:
    _repo(tmp_path, **{"a.txt": "a\n"})
    coord = _coord(tmp_path)
    coord.workspace_for("T1")
    coord.integrate("T1")
    final = coord.finalize(succeeded=False, mode="working_tree")
    assert final.preserved_branch is None
    assert _git(tmp_path, "branch", "--list", "keystone/*").strip() == ""


def test_assistant_worktree_does_not_run_repository_commit_hooks(tmp_path: Path) -> None:
    _repo(tmp_path, **{"a.txt": "a\n"})
    hook = tmp_path / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    coord = _coord(tmp_path)
    _task_writes(coord, "T1", **{"a.txt": "changed\n"})
    assert coord.finalize(succeeded=True, mode="working_tree").files_applied == ("a.txt",)


def test_never_initializes_git_for_the_assistant(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    coord = _coord(tmp_path)
    assert coord.enabled is False
    assert not (tmp_path / ".git").exists()


def test_never_creates_a_baseline_commit_for_the_assistant(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    coord = _coord(tmp_path)
    assert coord.enabled is False
    assert (
        subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"], cwd=tmp_path, capture_output=True
        ).returncode
        != 0
    )
