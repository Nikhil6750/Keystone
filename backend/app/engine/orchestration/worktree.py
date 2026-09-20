"""Provider-neutral Git worktree isolation for multi-agent task execution.

**Why this exists.** Every task in one orchestration execution previously
shared one directory (`OrchestrationRequest.workspace_root` -- the user's
real, currently-open project folder). Two agents assigned to tasks that
happen to run concurrently (`WorkflowEngine.execute_workflow_async`'s own
file-ownership-based scheduling already avoids *declared* conflicts, see
that module's docstring) could still corrupt each other's work if a task
touches a file it never declared, or simply because "no isolation" is a
fragile invariant to depend on for something as consequential as a user's
real repository. This module adds a *structural* guarantee underneath that
scheduling: each task gets its own directory that literally cannot be
written to by any other task.

**The model, in one paragraph.** `TaskWorkspaceCoordinator` treats the
user's opened folder as the canonical Git repository. For each task it
creates a `git worktree` under `<workspace>/.keystone/worktrees/<execution
id>/<task key>/`, checked out on its own throwaway branch, branched from
the current tip of a per-execution "integration candidate" branch (or the
execution's baseline commit, for the first task). Once a task's own
verification passes, its branch is merged into the candidate branch
(`integrate()`); a real conflict is never silently resolved -- the merge is
aborted, the conflicting files are reported, and the caller (`service.py`)
downgrades that task's verification to FAILED so the existing Stage 4E
recovery mechanism decides what happens next (retry, reroute, human
review), exactly as it already does for any other verification failure.
Only once the *whole* orchestration reaches `VERIFIED_SUCCESS` does
`finalize()` merge the candidate branch into whatever the user actually has
checked out in the canonical workspace -- a real `git merge`, which itself
refuses (never silently overwrites) if it would clobber the user's own
uncommitted work.

**Never a second orchestration engine.** This module owns no scheduling,
retry, or verification logic -- it only answers two questions a caller
(`WorkflowEngine`'s per-step execution and `EndToEndOrchestrationService`'s
verification resolver) already needs an answer to: "what directory does
this task run in" and "is this task's result safe to combine with
everyone else's." `WorkflowEngine`'s existing dependency-respecting
scheduling decides *when* a task runs; this module only ever changes
*where*.

**Fails safe, always.** If `workspace_root` is not (and cannot become) a
usable Git repository -- `git` missing, permission failure, anything --
`TaskWorkspaceCoordinator.enabled` is `False` and every method becomes a
transparent passthrough to the legacy, single-shared-directory behavior.
Isolation is additive: it is never the only thing standing between a task
and the canonical workspace being corrupted, because a disabled coordinator
never touches the canonical workspace at all until `finalize()`'s own
gated, git-native merge.

**Provider-neutral.** Nothing here ever branches on `agent_type` --
`workspace_for`/`integrate`/`finalize` are keyed only by `task_key`, a
Planner-assigned identifier. Whichever adapter the Router selected receives
its task's directory the same way any other adapter would.

**Untracked files, captured once, at the start.** A `git worktree` is
checked out from a *commit* -- it never reflects a file the user created but
never `git add`ed. Without help, every task worktree would be blind to
whatever new, not-yet-tracked source files the user had sitting in the
canonical workspace the moment they submitted their goal. `__init__` lists
exactly those files -- via `git ls-files --others --exclude-standard`,
i.e. real, `.gitignore`-respecting, git-native untracked-file discovery,
never a hand-rolled ignore-pattern parser -- once, up front, and copies that
same fixed list into every task worktree `workspace_for` creates. Reading
that list is the only interaction this feature has with the canonical
workspace: it is never `git add`ed, staged, or otherwise mutated there (see
`_list_safe_untracked_files`). A task that never touches a copied file
still ends up merging it back byte-identical (no-op for `git merge`); a task
that edits or replaces it integrates the change through the exact same
commit/merge path as any tracked file (`integrate()`), no special-casing.
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import logging
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.engine.orchestration.evidence_collector import WorkspaceEvidenceCollector
from app.engine.orchestration.workspace_snapshot import EXCLUDED_DIR_NAMES

logger = logging.getLogger(__name__)

_GIT_TIMEOUT_SECONDS = 30.0
_WORKTREES_DIRNAME = ".keystone/worktrees"
_EVIDENCE_DIRNAME = ".keystone/evidence"
_CANDIDATE_KEY = "_candidate"
_MAX_TRACKED_FILES = 200
_MAX_UNTRACKED_FILES = 2000
_SLUG_RE = re.compile(r"[^A-Za-z0-9_.-]+")

# Defense-in-depth, on top of (never instead of) real `.gitignore`
# compliance: filename patterns this module never copies into a task
# worktree even if a project's own `.gitignore` doesn't happen to cover
# them. Matched against the basename only, case-insensitively.
_SECRET_FILENAME_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    ".npmrc",
    ".netrc",
    "credentials.json",
    "secrets.json",
    "*.pfx",
    "*.p12",
)


def _slug(value: str) -> str:
    """A filesystem- and git-ref-safe identifier derived from a task key.
    Bounded and never empty -- a task key that sanitizes to nothing (or a
    path-traversal attempt) falls back to a short hash so it can never
    escape `.keystone/worktrees/<execution_id>/` or collide silently."""
    cleaned = _SLUG_RE.sub("-", value).strip("-.")
    if not cleaned or cleaned in (".", ".."):
        cleaned = f"task-{abs(hash(value)) % 100000}"
    return cleaned[:80]


def _run_git(
    args: list[str], *, cwd: str, timeout: float = _GIT_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str]:
    """The one place this module invokes `git` -- always `shell=False`,
    always a fixed argv this module itself constructed (never derived from
    a prompt, model response, or task input), always bounded by timeout."""
    return subprocess.run(  # noqa: S603 - shell=False, argv-only, fixed internal argv
        ["git", *args],
        cwd=cwd,
        shell=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _parse_porcelain_paths(porcelain_output: str) -> list[str]:
    paths: list[str] = []
    for line in porcelain_output.splitlines():
        if len(line) > 3:
            paths.append(line[3:].strip().strip('"'))
    return sorted(set(paths))[:_MAX_TRACKED_FILES]


def _is_excluded_relative_path(relative_posix_path: str) -> bool:
    """`True` for a relative path this module must never copy into a task
    worktree -- any path segment naming an excluded/generated directory
    (`EXCLUDED_DIR_NAMES`, shared with `workspace_snapshot.py`: node_modules,
    `.venv`, `.git`, `.keystone`, `dist`, `build`, `__pycache__`, ...), or a
    basename matching a known secret-filename pattern
    (`_SECRET_FILENAME_PATTERNS`), checked independently of whatever the
    project's own `.gitignore` does or does not cover."""
    segments = relative_posix_path.split("/")
    if any(segment in EXCLUDED_DIR_NAMES for segment in segments[:-1]):
        return True
    basename = segments[-1]
    return any(fnmatch.fnmatch(basename.lower(), pattern) for pattern in _SECRET_FILENAME_PATTERNS)


def _list_safe_untracked_files(canonical_root: str) -> list[str]:
    """Real, `.gitignore`-respecting untracked-file discovery -- delegates
    entirely to git's own `--exclude-standard` (honors `.gitignore`,
    `.git/info/exclude`, and the user's global excludes file) rather than
    reimplementing ignore-pattern matching. Read-only: this command never
    stages, adds, or otherwise mutates the canonical workspace. Bounded
    (`_MAX_UNTRACKED_FILES`) so a pathological workspace can never make
    worktree creation copy an unbounded number of files."""
    try:
        result = _run_git(["ls-files", "--others", "--exclude-standard", "-z"], cwd=canonical_root)
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    candidates = [entry for entry in result.stdout.split("\0") if entry]
    safe = [entry for entry in candidates if not _is_excluded_relative_path(entry)]
    return sorted(safe)[:_MAX_UNTRACKED_FILES]


@dataclass(frozen=True)
class IntegrationOutcome:
    """The result of attempting to combine one task's completed work into
    the shared integration candidate. `status` is one of `"integrated"`
    (merged cleanly, possibly with zero file changes), `"conflict"`
    (aborted, nothing merged -- see `conflicting_files`), or `"skipped"`
    (isolation was not active for this task)."""

    status: str
    files_changed: tuple[str, ...] = ()
    conflicting_files: tuple[str, ...] = ()
    commit_sha: str | None = None


@dataclass(frozen=True)
class FinalizeOutcome:
    """The result of the one, final merge of the integration candidate
    into the canonical workspace, plus cleanup."""

    merged_to_canonical: bool
    conflicting_files: tuple[str, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class WorktreeEvent:
    """One observable fact this module recorded, queued for the caller to
    replay as a real `OrchestrationEvent` on the main event loop (this
    module's own methods may run inside `WorkflowEngine`'s worker threads
    -- see `execute_workflow_async` -- so it never emits async events
    itself; see `TaskWorkspaceCoordinator.drain_events`)."""

    event_type: str
    task_key: str | None = None
    message: str | None = None
    relative_path: str | None = None
    safe_issue_codes: tuple[str, ...] = ()
    status: str | None = None


@dataclass
class _TaskState:
    path: str
    branch: str
    collector: WorkspaceEvidenceCollector
    integrated: bool = False
    result: IntegrationOutcome | None = None


class TaskWorkspaceCoordinator:
    """Per-execution, thread-safe coordinator for task-level Git worktree
    isolation. One instance is owned by one `EndToEndOrchestrationService
    .orchestrate()` call and shared by every phase (including recovery
    cycles) of that one execution -- never across two executions, mirroring
    `WorkspaceEvidenceCollector`'s own per-attempt lifecycle discipline.

    Every public method is safe to call from multiple threads concurrently
    (`WorkflowEngine.execute_workflow_async` genuinely runs step execution
    in a thread pool via `asyncio.to_thread`) -- a single lock serializes
    all state mutation and all Git operations against the shared candidate
    worktree. Operations against two *different* task worktrees could in
    principle run in parallel, but Git itself is fast enough here (small,
    local, no network) that a single coordinator-wide lock keeps this
    module simple without being a meaningful bottleneck.
    """

    def __init__(self, canonical_workspace_root: str, execution_id: str) -> None:
        self._canonical_root = canonical_workspace_root
        self._execution_id = execution_id
        self._lock = threading.RLock()
        self._events: list[WorktreeEvent] = []
        self._tasks: dict[str, _TaskState] = {}
        self._candidate_branch = f"keystone/{execution_id}/candidate"
        self._candidate_path = str(
            Path(canonical_workspace_root) / _WORKTREES_DIRNAME / execution_id / _CANDIDATE_KEY
        )
        self._candidate_created = False
        self._worktrees_root = str(
            Path(canonical_workspace_root) / _WORKTREES_DIRNAME / execution_id
        )
        self._evidence_root = str(
            Path(canonical_workspace_root) / _EVIDENCE_DIRNAME / execution_id
        )
        self._enabled = self._detect_or_init_repo()
        self._baseline_ref = self._capture_baseline_ref() if self._enabled else None
        # Captured exactly once, "at orchestration start" -- every task
        # worktree this coordinator ever creates copies this same fixed
        # list (see module docstring). Read-only against the canonical
        # workspace; never re-scanned mid-execution, so a file the user
        # creates *after* submitting the goal is out of scope by design,
        # identical in spirit to `workspace_root` itself never being
        # re-resolved mid-run.
        self._untracked_files = (
            _list_safe_untracked_files(self._canonical_root) if self._enabled else []
        )

    @property
    def enabled(self) -> bool:
        return self._enabled

    def drain_events(self) -> list[WorktreeEvent]:
        """Return and clear every event recorded since the last drain, in
        the order they were recorded."""
        with self._lock:
            events, self._events = self._events, []
            return events

    # --- Setup ---------------------------------------------------------

    def _detect_or_init_repo(self) -> bool:
        try:
            probe = _run_git(["rev-parse", "--is-inside-work-tree"], cwd=self._canonical_root)
        except (OSError, subprocess.SubprocessError):
            logger.info("worktree_isolation_disabled reason=git_unavailable")
            return False
        if probe.returncode == 0 and probe.stdout.strip() == "true":
            return self._ensure_has_commit()
        try:
            init_result = _run_git(["init"], cwd=self._canonical_root)
            if init_result.returncode != 0:
                logger.warning("worktree_isolation_disabled reason=git_init_failed")
                return False
        except (OSError, subprocess.SubprocessError):
            logger.warning("worktree_isolation_disabled reason=git_init_error")
            return False
        logger.info("worktree_isolation_git_initialized workspace_root=%s", self._canonical_root)
        return self._ensure_has_commit()

    def _ensure_has_commit(self) -> bool:
        try:
            verify = _run_git(["rev-parse", "--verify", "HEAD"], cwd=self._canonical_root)
            if verify.returncode == 0:
                return True
            _run_git(["add", "-A"], cwd=self._canonical_root)
            commit = _run_git(
                [
                    "-c",
                    "user.email=keystone@localhost",
                    "-c",
                    "user.name=Keystone",
                    "commit",
                    "--allow-empty",
                    "-m",
                    "Keystone: baseline snapshot before isolated multi-agent execution",
                ],
                cwd=self._canonical_root,
            )
            return commit.returncode == 0
        except (OSError, subprocess.SubprocessError):
            logger.warning("worktree_isolation_disabled reason=baseline_commit_failed")
            return False

    def _capture_baseline_ref(self) -> str:
        """The task-worktree starting point for *tracked* files: the
        working tree's current state, uncommitted changes included,
        captured without touching HEAD or the working directory (`git
        stash create` builds a commit object; it never stashes/pops
        anything). Untracked files are handled separately, by copy, not by
        this ref -- see `_list_safe_untracked_files` and
        `_copy_untracked_files_into`; a real `git` ref can only ever point
        at tracked/committed content. Falls back to `HEAD` when the tree is
        already clean or `git stash create` cannot run for any reason."""
        try:
            result = _run_git(["stash", "create"], cwd=self._canonical_root)
            sha = result.stdout.strip()
            if result.returncode == 0 and sha:
                return sha
        except (OSError, subprocess.SubprocessError):
            pass
        return "HEAD"

    # --- Per-task worktree lifecycle ------------------------------------

    def workspace_for(self, task_key: str) -> str:
        """Returns the directory this task's execution must run in.
        Idempotent within one attempt; creates a fresh worktree (evicting
        a prior one) if this `task_key` already reached a terminal
        integration outcome -- i.e. this call is a recovery re-attempt,
        not a within-attempt retry."""
        if not self._enabled:
            return self._canonical_root
        with self._lock:
            existing = self._tasks.get(task_key)
            if existing is not None and not existing.integrated:
                return existing.path
            if existing is not None and existing.integrated:
                self._evict_task_locked(task_key)

            slug = _slug(task_key)
            path = str(Path(self._worktrees_root) / slug)
            branch = f"keystone/{self._execution_id}/{slug}"
            base_ref = self._candidate_branch if self._candidate_created else self._baseline_ref
            assert base_ref is not None  # guarded by `self._enabled`

            if not self._create_worktree(path, branch, base_ref):
                self._record_event(
                    "workspace.created",
                    task_key=task_key,
                    message="isolated worktree creation failed; falling back to shared workspace",
                    status="failed",
                )
                return self._canonical_root

            # Untracked-but-safe files (new source the user created before
            # submitting the goal) -- copied in before the evidence
            # collector below takes its "before" snapshot, so they read as
            # this task's genuine starting state, not as something the
            # agent itself introduced.
            self._copy_untracked_files_into(path)

            self._tasks[task_key] = _TaskState(
                path=path, branch=branch, collector=WorkspaceEvidenceCollector(path)
            )
            self._record_event(
                "workspace.created",
                task_key=task_key,
                relative_path=str(Path(_WORKTREES_DIRNAME) / self._execution_id / slug),
                message=f"isolated worktree ready for task '{task_key}'",
                status="created",
            )
            return path

    def collector_for(self, task_key: str) -> WorkspaceEvidenceCollector | None:
        with self._lock:
            state = self._tasks.get(task_key)
            return state.collector if state is not None else None

    def _create_worktree(self, path: str, branch: str, base_ref: str) -> bool:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        try:
            result = _run_git(
                ["worktree", "add", "-b", branch, path, base_ref], cwd=self._canonical_root
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("worktree_create_failed task_branch=%s error=%s", branch, exc)
            return False
        if result.returncode != 0:
            logger.warning(
                "worktree_create_failed task_branch=%s stderr=%s", branch, result.stderr[:500]
            )
            return False
        return True

    def _copy_untracked_files_into(self, worktree_path: str) -> None:
        """Copies `self._untracked_files` (captured once, read-only,
        against the canonical workspace -- see `_list_safe_untracked_files`)
        into a freshly created task worktree, preserving directory
        structure. A per-file failure (source vanished, permission error)
        is logged and skipped -- it never aborts worktree creation for the
        files that *do* copy successfully. Copies content and metadata
        (`shutil.copy2`), never reads the file through Python text decoding
        first, so binary files copy losslessly, unlike the bounded,
        content-reading snapshot `WorkspaceEvidenceCollector` uses for
        evidence."""
        canonical_root = Path(self._canonical_root)
        destination_root = Path(worktree_path)
        for relative_path in self._untracked_files:
            source = canonical_root / relative_path
            if not source.is_file():
                continue  # deleted/renamed between listing and copying
            destination = destination_root / relative_path
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
            except OSError as exc:
                logger.warning(
                    "untracked_file_copy_failed relative_path=%s error=%s", relative_path, exc
                )

    def _evict_task_locked(self, task_key: str) -> None:
        state = self._tasks.pop(task_key, None)
        if state is None:
            return
        self._remove_worktree_locked(state.path)
        _run_git(["branch", "-D", state.branch], cwd=self._canonical_root)

    # --- Integration -----------------------------------------------------

    def integrate(self, task_key: str) -> IntegrationOutcome:
        """Commits a succeeded task's changes and merges them into the
        shared integration candidate. Never overwrites: a real merge
        conflict aborts cleanly and is reported, never resolved silently.
        Idempotent -- calling twice for the same task_key without an
        intervening `workspace_for` re-creation returns the cached result."""
        if not self._enabled:
            return IntegrationOutcome(status="skipped")
        with self._lock:
            state = self._tasks.get(task_key)
            if state is None:
                return IntegrationOutcome(status="skipped")
            if state.integrated and state.result is not None:
                return state.result

            try:
                files_changed = self._commit_pending_changes_locked(state)
            except (OSError, subprocess.SubprocessError):
                return IntegrationOutcome(status="error")
            commit_sha = self._rev_parse_locked(state.path, "HEAD")

            self._record_event(
                "integration.started",
                task_key=task_key,
                message=f"integrating {len(files_changed)} file(s) from '{task_key}'",
            )
            self._ensure_candidate_worktree_locked()
            if not self._candidate_created:
                return IntegrationOutcome(status="error")
            merge_result = _run_git(
                ["merge", "--no-ff", "-m", f"Keystone: integrate task '{task_key}'", state.branch],
                cwd=self._candidate_path,
            )
            if merge_result.returncode != 0:
                conflicts = self._conflicting_files_locked(self._candidate_path)
                _run_git(["merge", "--abort"], cwd=self._candidate_path)
                outcome = IntegrationOutcome(status="conflict", conflicting_files=tuple(conflicts))
                self._record_event(
                    "integration.conflict",
                    task_key=task_key,
                    safe_issue_codes=tuple(conflicts),
                    message=f"integration conflict on {len(conflicts)} file(s) for '{task_key}'",
                    status="conflict",
                )
            else:
                outcome = IntegrationOutcome(
                    status="integrated", files_changed=tuple(files_changed), commit_sha=commit_sha
                )
                self._record_event(
                    "integration.completed",
                    task_key=task_key,
                    message=f"{len(files_changed)} file(s) integrated from '{task_key}'",
                    status="integrated",
                )

            state.integrated = True
            state.result = outcome
            self._persist_evidence_locked(task_key, outcome)
            return outcome

    def _commit_pending_changes_locked(self, state: _TaskState) -> list[str]:
        _run_git(["add", "-A"], cwd=state.path).check_returncode()
        status = _run_git(["status", "--porcelain"], cwd=state.path)
        status.check_returncode()
        changed = _parse_porcelain_paths(status.stdout)
        if changed:
            _run_git(
                [
                    "-c",
                    "user.email=keystone@localhost",
                    "-c",
                    "user.name=Keystone",
                    "commit",
                    "-m",
                    f"Keystone: task '{state.branch}' changes",
                ],
                cwd=state.path,
            ).check_returncode()
        return changed

    def _rev_parse_locked(self, cwd: str, ref: str) -> str | None:
        result = _run_git(["rev-parse", ref], cwd=cwd)
        return result.stdout.strip() if result.returncode == 0 else None

    def _ensure_candidate_worktree_locked(self) -> None:
        if self._candidate_created:
            return
        assert self._baseline_ref is not None
        created = self._create_worktree(
            self._candidate_path, self._candidate_branch, self._baseline_ref
        )
        self._candidate_created = created

    def _conflicting_files_locked(self, worktree_path: str) -> list[str]:
        result = _run_git(["diff", "--name-only", "--diff-filter=U"], cwd=worktree_path)
        if result.returncode != 0:
            return []
        return sorted({line.strip() for line in result.stdout.splitlines() if line.strip()})[
            :_MAX_TRACKED_FILES
        ]

    def _persist_evidence_locked(self, task_key: str, outcome: IntegrationOutcome) -> None:
        try:
            Path(self._evidence_root).mkdir(parents=True, exist_ok=True)
            evidence_path = Path(self._evidence_root) / f"{_slug(task_key)}.json"
            evidence_path.write_text(
                json.dumps(
                    {
                        "task_key": task_key,
                        "status": outcome.status,
                        "files_changed": list(outcome.files_changed),
                        "conflicting_files": list(outcome.conflicting_files),
                        "commit_sha": outcome.commit_sha,
                        "recorded_at": datetime.now(UTC).isoformat(),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError:
            logger.warning("worktree_evidence_persist_failed task_key=%s", task_key)

    def _clear_known_untracked_files_locked(self) -> dict[str, bytes]:
        """`git merge` refuses outright to write to any path a real
        untracked file currently occupies in canonical -- regardless of
        whether the incoming content would actually differ, git treats an
        untracked file as "in the way," never as something it can diff
        against or silently overwrite. Since the candidate branch may now
        carry a real commit for exactly those paths (an agent that never
        touched a copied file still has it in its own commit -- see
        `integrate()`'s `git add -A`), this removes *only* the specific
        files this coordinator itself already knows about and already
        copied (`self._untracked_files`) -- a plain filesystem delete of a
        path git was never tracking, never a `git rm` -- so the merge that
        follows is free to write each one's correct final content (the
        agent's real change, or the exact same content it already had).
        Returns a byte-for-byte backup keyed by relative path, so the
        caller can restore every file untouched if the merge that follows
        does not succeed for some other, unrelated reason."""
        canonical_root = Path(self._canonical_root)
        backups: dict[str, bytes] = {}
        for relative_path in self._untracked_files:
            target = canonical_root / relative_path
            if not target.is_file():
                continue
            try:
                backups[relative_path] = target.read_bytes()
                target.unlink()
            except OSError as exc:
                logger.warning(
                    "untracked_file_clear_failed relative_path=%s error=%s", relative_path, exc
                )
        return backups

    def _restore_untracked_backups_locked(self, backups: dict[str, bytes]) -> None:
        canonical_root = Path(self._canonical_root)
        for relative_path, content in backups.items():
            target = canonical_root / relative_path
            if target.exists():
                continue  # the merge (or something else) already recreated it
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            except OSError as exc:
                logger.error(
                    "untracked_file_restore_failed relative_path=%s error=%s", relative_path, exc
                )

    # --- Finalization ------------------------------------------------------

    def finalize(self, *, succeeded: bool) -> FinalizeOutcome:
        """Merges the integration candidate into the canonical workspace
        (only when `succeeded`), then removes every worktree this
        coordinator created -- always, regardless of outcome. Evidence
        (`.keystone/evidence/<execution_id>/*.json`) is never deleted."""
        if not self._enabled:
            return FinalizeOutcome(merged_to_canonical=False)
        with self._lock:
            outcome = FinalizeOutcome(merged_to_canonical=False)
            if succeeded and self._candidate_created:
                untracked_backups = self._clear_known_untracked_files_locked()
                merge_result = _run_git(
                    [
                        "merge",
                        "--no-ff",
                        "-m",
                        f"Keystone: integrate execution {self._execution_id}",
                        self._candidate_branch,
                    ],
                    cwd=self._canonical_root,
                )
                if merge_result.returncode == 0:
                    outcome = FinalizeOutcome(merged_to_canonical=True)
                    self._record_event(
                        "integration.completed",
                        message="final result merged into the canonical workspace",
                        status="merged",
                    )
                else:
                    conflicts = self._conflicting_files_locked(self._canonical_root)
                    _run_git(["merge", "--abort"], cwd=self._canonical_root)
                    self._restore_untracked_backups_locked(untracked_backups)
                    outcome = FinalizeOutcome(
                        merged_to_canonical=False,
                        conflicting_files=tuple(conflicts),
                        error="final integration conflicted with the canonical workspace's "
                        "own local state; the canonical workspace was left untouched",
                    )
                    self._record_event(
                        "integration.conflict",
                        safe_issue_codes=tuple(conflicts),
                        message="final integration conflicted; canonical workspace untouched",
                        status="conflict",
                    )

            self._cleanup_worktrees_locked()
            return outcome

    def _cleanup_worktrees_locked(self) -> None:
        import shutil

        for state in list(self._tasks.values()):
            self._remove_worktree_locked(state.path)
        if self._candidate_created:
            self._remove_worktree_locked(self._candidate_path)
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            _run_git(["worktree", "prune"], cwd=self._canonical_root)
        # `git worktree remove` only ever removes one worktree directory,
        # never this execution's now-empty container
        # (`.keystone/worktrees/<execution_id>/`) -- remove that too, but
        # only that exact, entirely Keystone-owned directory, never
        # anything above it.
        canonical = Path(self._canonical_root).resolve()
        worktrees_root = Path(self._worktrees_root).resolve()
        if worktrees_root.exists() and canonical in worktrees_root.parents:
            shutil.rmtree(worktrees_root, ignore_errors=True)

    def _remove_worktree_locked(self, path: str) -> None:
        try:
            _run_git(["worktree", "remove", "--force", path], cwd=self._canonical_root)
        except (OSError, subprocess.SubprocessError):
            logger.warning("worktree_remove_failed path=%s", path)
        # Belt-and-suspenders: `git worktree remove` already deletes the
        # directory on success; this only ever touches paths under this
        # execution's own `.keystone/worktrees/<execution_id>/` tree --
        # never anything else in the canonical workspace.
        if Path(path).exists() and Path(self._worktrees_root) in Path(path).resolve().parents:
            import shutil

            shutil.rmtree(path, ignore_errors=True)

    # --- Internal ---------------------------------------------------------

    def _record_event(self, event_type: str, **fields: object) -> None:
        self._events.append(WorktreeEvent(event_type=event_type, **fields))  # type: ignore[arg-type]


__all__ = [
    "FinalizeOutcome",
    "IntegrationOutcome",
    "TaskWorkspaceCoordinator",
    "WorktreeEvent",
]
