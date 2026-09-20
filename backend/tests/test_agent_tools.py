"""The API-model tool set: every file operation is confined to one worktree,
commands are allowlisted and bounded, and no secret reaches a child process."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.adapters.agent_tools import SandboxLimits, ToolError, WorkspaceSandbox, tool_schemas


@pytest.fixture
def box(tmp_path: Path) -> WorkspaceSandbox:
    root = tmp_path / "worktree"
    root.mkdir()
    return WorkspaceSandbox(
        str(root), SandboxLimits(max_output_chars=2000, command_timeout_seconds=20)
    )


def test_exactly_the_seven_documented_tools_are_exposed():
    names = [s["function"]["name"] for s in tool_schemas()]
    assert names == [
        "list_files",
        "read_file",
        "write_file",
        "search_files",
        "run_command",
        "run_tests",
        "git_diff",
    ]
    assert all(s["type"] == "function" for s in tool_schemas())


# --- filesystem confinement ----------


def test_write_read_list_search_inside_the_worktree(box):
    assert "wrote src/a.txt" in box.execute(
        "write_file", {"path": "src/a.txt", "content": "hello needle"}
    )
    assert box.execute("read_file", {"path": "src/a.txt"}) == "hello needle"
    assert "src/a.txt" in box.execute("list_files", {})
    assert "src/a.txt:1:" in box.execute("search_files", {"pattern": "needle"})
    inside_abs = str(box.root / "src" / "a.txt")
    assert box.execute("read_file", {"path": inside_abs}) == "hello needle"


@pytest.mark.parametrize("tool", ["read_file", "write_file", "list_files", "search_files"])
@pytest.mark.parametrize("bad", ["../escape.txt", "sub/../../escape.txt", "..", "../.."])
def test_parent_traversal_is_rejected_for_every_tool(box, tool, bad):
    args = {"path": bad, "content": "x", "pattern": "x"}
    args = {
        k: v
        for k, v in args.items()
        if k
        in {
            "read_file": {"path"},
            "write_file": {"path", "content"},
            "list_files": {"path"},
            "search_files": {"path", "pattern"},
        }[tool]
    }
    with pytest.raises(ToolError, match="outside the task workspace"):
        box.execute(tool, args)
    assert not (box.root.parent / "escape.txt").exists()


def test_absolute_paths_outside_the_worktree_are_rejected(box, tmp_path):
    outside = tmp_path / "canonical.txt"
    outside.write_text("canonical secret")
    with pytest.raises(ToolError, match="outside the task workspace"):
        box.execute("read_file", {"path": str(outside)})
    with pytest.raises(ToolError, match="outside the task workspace"):
        box.execute("write_file", {"path": str(tmp_path / "new.txt"), "content": "x"})
    assert not (tmp_path / "new.txt").exists()


def test_symlink_pointing_out_of_the_worktree_is_rejected(box, tmp_path):
    target = tmp_path / "outside_dir"
    target.mkdir()
    (target / "secret.txt").write_text("secret")
    link = box.root / "link"
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform/privilege")
    with pytest.raises(ToolError, match="outside the task workspace"):
        box.execute("read_file", {"path": "link/secret.txt"})
    with pytest.raises(ToolError, match="outside the task workspace"):
        box.execute("write_file", {"path": "link/new.txt", "content": "x"})
    assert not (target / "new.txt").exists()


def test_git_and_keystone_metadata_are_never_accessible(box):
    (box.root / ".git").mkdir()
    (box.root / ".git" / "config").write_text("x")
    with pytest.raises(ToolError, match="not accessible"):
        box.execute("read_file", {"path": ".git/config"})
    with pytest.raises(ToolError, match="not accessible"):
        box.execute("write_file", {"path": ".keystone/x", "content": "x"})
    assert ".git" not in box.execute("list_files", {})


def test_bad_arguments_are_refused_not_crashing(box):
    with pytest.raises(ToolError, match="unknown tool"):
        box.execute("delete_everything", {})
    with pytest.raises(ToolError, match="missing required"):
        box.execute("write_file", {"path": "a"})
    with pytest.raises(ToolError, match="unexpected argument"):
        box.execute("read_file", {"path": "a", "mode": "rw"})
    with pytest.raises(ToolError, match="non-empty string"):
        box.execute("read_file", {"path": 5})


def test_large_writes_and_outputs_are_bounded(box):
    with pytest.raises(ToolError, match="exceeds"):
        box.execute("write_file", {"path": "big.txt", "content": "x" * 600_000})
    box.execute("write_file", {"path": "long.txt", "content": "y" * 15_000})
    assert "[output truncated]" in box.execute("read_file", {"path": "long.txt"})


# --- commands ----------


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf .",
        "powershell -Command dir",
        "curl http://example.com",
        "npx some-package",
        "python script.py && whoami",
        "python script.py | more",
        "python script.py > out.txt",
        'python -c "print(1)"',
        'node -e "1"',
        "git commit -m x",
        "git push",
        "npm publish",
    ],
)
def test_disallowed_commands_are_rejected(box, command):
    with pytest.raises(ToolError):
        box.execute("run_command", {"command": command})


@pytest.mark.parametrize(
    "command",
    [
        "python ../outside.py",
        "python C:/Windows/system32/x.py",
        "python /etc/passwd",
        "python script.py --out=../../x",
        "python ~/x.py",
    ],
)
def test_commands_operating_outside_the_worktree_are_rejected(box, command):
    with pytest.raises(ToolError, match="outside the task workspace"):
        box.execute("run_command", {"command": command})


def test_an_allowed_command_runs_in_the_worktree_and_reports_its_exit_code(box):
    (box.root / "where.py").write_text("import os;print(os.getcwd())")
    out = box.execute("run_command", {"command": "python where.py"})
    assert out.startswith("exit code 0")
    assert str(box.root) in out
    (box.root / "fail.py").write_text("import sys;sys.exit(3)")
    assert box.execute("run_command", {"command": "python fail.py"}).startswith("exit code 3")


def test_command_timeout_kills_the_process_tree(box):
    (box.root / "hang.py").write_text(
        "import subprocess,sys,time\n"
        "subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)'])\n"
        "time.sleep(120)\n"
    )
    started = time.monotonic()
    with pytest.raises(ToolError, match="timed out"):
        box.execute("run_command", {"command": "python hang.py", "timeout_seconds": 2})
    assert time.monotonic() - started < 30


def test_secrets_are_not_inherited_by_commands(box, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-SECRET-VALUE")
    monkeypatch.setenv("SOME_OTHER_TOKEN", "tok-123")
    (box.root / "env.py").write_text(
        "import os;print([k for k in os.environ if 'KEY' in k or 'TOKEN' in k])"
    )
    out = box.execute("run_command", {"command": "python env.py"})
    assert "OPENROUTER_API_KEY" not in out and "SOME_OTHER_TOKEN" not in out
    assert "sk-or-SECRET-VALUE" not in out


def test_run_tests_autodetects_unittest_and_reports_failures(box):
    (box.root / "test_x.py").write_text(
        "import unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_a(self):\n"
        "        self.assertEqual(1, 2)\n"
        "if __name__ == '__main__':\n"
        "    unittest.main()\n"
    )
    out = box.execute("run_tests", {})
    assert "exit code 1" in out and "FAIL" in out


def test_git_diff_shows_only_this_worktrees_changes(box):
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    subprocess.run(["git", "init", "-q"], cwd=box.root, check=True, env=env)
    (box.root / "a.txt").write_text("one\n")
    subprocess.run(["git", "add", "."], cwd=box.root, check=True, env=env)
    subprocess.run(["git", "commit", "-qm", "i"], cwd=box.root, check=True, env=env)
    (box.root / "a.txt").write_text("two\n")
    out = box.execute("git_diff", {})
    assert "a.txt" in out and "+two" in out
    _ = sys  # keep import used
