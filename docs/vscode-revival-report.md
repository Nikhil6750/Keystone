# KeyStone VS Code revival: implementation and verification report

This is the historical takeover report. See the [0.2.1 release certification](FINAL_CERTIFICATION_REPORT.md) for the current model configuration, package and test results.

Branch: `feature/vscode-revival` (from `feature/terminal-orchestration-demo` at `7b89cb8`). Not merged, pushed or published.

This report records what was found, what was changed, and what was verified. It separates what was observed in real runs from what is covered only by deterministic tests.

## 1. Status

KeyStone works end to end as a VS Code extension. The extension starts a local engine, discovers Claude Code and Codex from their CLIs, plans and assigns tasks, and runs them concurrently in isolated Git worktrees. It moves work to the other agent when one fails, runs the project's own checks, and applies the verified result to the working tree as uncommitted changes. The packaged VSIX builds from this branch.

The main limitation found during verification is outside KeyStone. On the test machine, Codex is configured (in the user's `~/.codex/config.toml`) with a model that the signed-in ChatGPT account cannot use, so every Codex execution fails. KeyStone now reports that exact reason on the Codex indicator and moves Codex's tasks to Claude Code. Real runs therefore finished with Claude Code doing all of the work. A successful real Codex execution could not be shown without changing the user's Codex configuration, which KeyStone must not do.

## 2. What was found

| Area | Finding |
| --- | --- |
| Extension build | `npm run typecheck` failed: `src/api/engineClient.ts` imported a non-existent `../../../shared-contracts` module (an unused placeholder). |
| Extension engine handling | The engine had to be started manually (`keystone.engine.command`/`cwd` settings) and was expected on fixed port 8000. The webview proxied HTTP to it with no authentication. |
| Extension UI | The UI centred on a multi-step "Connect Agent" identity wizard and several tabs or pages, not on asking for work. |
| Backend tests | 2724 passed, 2 failed. Both failures came from a stale, git-ignored, zero-byte `backend/keystone.db` left in the checkout (the tests assert that importing the app creates no database). |
| Planning | Plans for VS Code requests came from deterministic templates that did not follow the request (for example, "dashboard with auth" became a Python `auth.py` chain). |
| Delivery | Finalising merged and committed into the user's branch, could `git init` and create a baseline commit, and used `git stash create`. None of that is acceptable for an assistant working in someone's open project. |
| Windows engine | When the engine's stdin was a pipe (needed to tie its lifetime to VS Code), every child `git` process hung for its 30 s timeout. A pending read on the inherited stdin handle blocks handle duplication on Windows. |
| Failover | Failover could not reroute. The router saw the alternative agent's status as `UNKNOWN` (there was no connection cache on this path), so it was ineligible. Recovery also re-picked the agent that had just failed. |
| Codex errors | `codex exec --json` writes its real error to stdout as JSONL. KeyStone showed only the stderr line "Reading prompt from stdin...", and retried three times. |

## 3. What changed

### Engine (`backend/`)

- **New `app/server.py`**: the entry point the extension starts. It binds `127.0.0.1` on a port the OS chooses, prints `KEYSTONE_READY {"port","pid"}`, requires the bearer token from `KEYSTONE_API_TOKEN`, keeps state in a per-workspace directory, and exits when its stdin closes (the VS Code window went away). The Windows stdin deadlock is fixed by moving the watched stdin to a private descriptor and pointing fd 0 at the null device. Child processes are also started with `stdin=DEVNULL`.
- **New `app/assistant/`**:
  - `routes.py` and `auth.py`: the assistant API (agents, workspace preflight, runs, cancel, details) and token middleware.
  - `agents.py`: agent status from each CLI's own version and sign-in output; no model calls.
  - `planner.py`: the agent planner, run read-only. Claude Code uses `--permission-mode dontAsk` with read-only tools; Codex uses `--sandbox read-only`. Its output is validated, and the deterministic fallback is used when it fails.
  - `checks.py`: project checks from manifests only.
  - `workspace.py`: preflight, plus Git init and the initial commit, both only when the user confirms them in the extension.
- **Orchestration**:
  - Each task runs in its own worktree. On the assistant path, a task fails rather than silently falling back to the user's folder when a worktree cannot be created.
  - Delivery writes the combined result into the working tree as uncommitted edits, all or nothing. A file the user changed during the run blocks delivery, and the result is kept on a branch.
  - Untracked user files copied into worktrees are not reported as agent changes.
  - Real cancellation: running agent process trees are killed and nothing is applied.
- **Failover**: the assistant path supplies agent availability to the router (`RegistryCandidateProvider.status_resolver`). Recovery now excludes agents that already failed a task, so failed tasks move to the other agent.
- **Codex**: errors are recovered from the JSONL on stdout. A model the account cannot use becomes a non-retryable "agent unavailable" failure, which is rerouted, with a message that names the model and the config file. The agent indicator shows that message.
- **Checks and repair**:
  - Failing checks get one repair pass by an agent working in the integration worktree.
  - A `package.json` script that an agent added or changed is never run automatically. After the repair pass, checks are detected again. A check that failed and whose script the repair then rewrote stays failed and unverified. This was found in a real run, see §6.
- The two baseline test failures were fixed by moving the stale `keystone.db` out of the checkout (it is git-ignored and was not part of the repository).

### Extension (`vscode-extension/`)

Rewritten around one view. The previous `api/`, `commands/`, `controllers/`, `core/`, `messaging/`, `providers/` and `services/` modules and the old webview pages, components and hooks were removed, together with their tests.

- `src/backend/`:
  - `pythonLocator.ts` finds Python 3.12+.
  - `backendManager.ts` starts one engine per window, either from the bundled engine with a private virtual environment created on first use from pinned requirements, or from `backend/.venv` in a development checkout. It parses the ready line, checks health, restarts the engine at most three times in five minutes, and stops it gracefully.
  - `apiClient.ts` handles HTTP and server-sent events with the token.
- `src/run/`:
  - `runController.ts` owns the run lifecycle: duplicate-submit guard, preflight, single-agent notice, event stream with polling fallback, stop, recovery after engine loss or a window reload, retry of failed tasks, and follow-up context.
  - `runState.ts` derives task states from engine events.
  - `conversationStore.ts` saves history per workspace with atomic writes.
  - `contextBuilder.ts` and `references.ts` handle follow-up context and file references.
- `src/views/assistantViewProvider.ts`: the webview. It opens referenced files (confined to the workspace), opens Source Control to review changes, suggests files for `@` references, and has settings and log actions.
- The webview is React 18 and uses the VS Code theme variables only. It has:
  - a header with the agent indicators and new, history and settings actions;
  - the empty state "KeyStone / Claude Code and Codex, working together. / What would you like to build?";
  - inline run cards with the plan grouped by agent, real task states, collapsed activity, and a completion summary with files, checks and remaining issues;
  - a bottom composer (Enter sends, Shift+Enter adds a line, `@` adds references, Stop).
- Content Security Policy: nonce-based scripts, and images only from the extension and `data:`.
- Packaging:
  - `scripts/bundle-backend.js` copies the engine and writes `requirements.txt` from the uv lockfile (29 pins).
  - `scripts/verify-package.js` checks the VSIX contents.
  - `.vscodeignore` keeps tests and sources out.

## 4. Architecture

```text
VS Code window
 ├─ Extension host (TypeScript)
 │    BackendManager ── spawns ──► engine (python -m app.server --port 0)
 │    ApiClient  ◄── loopback HTTP + SSE, bearer token ──►
 │    RunController ── ConversationStore (workspace storage, JSON)
 │    AssistantViewProvider ◄── postMessage ──► React webview
 └─ Engine (Python, FastAPI)
      /assistant: agents · preflight · runs · cancel · details
      EndToEndOrchestrationService
        plan (agent, read-only; fallback: deterministic)
        route (Claude Code: architecture/frontend/refactor; Codex: backend/tests/debug/review)
        execute (WorkflowEngine; worktree per task; ≤1 task per agent; dependencies)
        failover + bounded recovery (other agent)
        verify (task changed what it was asked to; project checks; one repair pass)
        deliver (all-or-nothing uncommitted edits, or preserved branch)
```

## 5. Test results

All figures are from runs on this branch on Windows 11, Python 3.13.3, Node 22.12.0 and VS Code 1.150.0.

| Suite | Result |
| --- | --- |
| Backend, full (`pytest`) | **2797 passed, 0 failed** (18:55). This run started before the last fixes (Codex error classification, repair re-detection, agent indicator); the final full run is in §5.1. |
| Backend, new assistant tests | 81 tests in 7 files: planner 22, orchestration 12, checks/workspace 15, API 13, delivery 7, agent errors 8, routing/prompt 4. All pass. |
| `ruff check app tests` | All checks passed. Two pre-existing test files that this branch does not touch are not `ruff format` clean; they were left unchanged. |
| `mypy app` (strict) | No issues in 287 source files. |
| Extension host unit tests (`node:test`) | 22 passed. |
| Webview tests (`vitest`) | 21 passed (2 files). The 55 tests of the removed webview were deleted together with the components they tested. They were replaced, not disabled. |
| Extension typecheck | Clean (extension and webview). |
| Extension-host suite (`npm run test:host`, real VS Code, real engine, real agents) | See §5.2. |

### 5.1 Final backend run

FINAL_BACKEND_RUN

### 5.2 Extension Development Host

`npm run test:host` launches the installed VS Code (1.150.0) as an Extension Development Host with an isolated user-data and extensions directory. It opens a throw-away Git repository containing an uncommitted user file, and runs these tests, unmocked:

1. activation;
2. every contributed command is registered;
3. `keystone.focus` resolves the view;
4. the engine starts;
5. both agents are discovered from their CLIs;
6. workspace preflight;
7. a real run that must create `NOTES.md`, with a duplicate submit that must be ignored and the user's file left untouched;
8. a follow-up that only makes sense with the conversation's context;
9. Stop while an agent is running a task, which must cancel and apply nothing;
10. history.

After VS Code exits, the runner checks that the engine process has exited too.

HOST_RESULTS

## 6. Real agent runs

Both agents were signed in: Claude Code 2.1.154 and Codex CLI 0.155.1. Runs used the engine exactly as the extension starts it (`python -m app.server`, random token, stdin lifetime pipe), against disposable repositories.

| Run | Request | What happened |
| --- | --- | --- |
| 1 (before fixes) | Add `slugify` and `wordCount` with tests | Claude Code planned 2 tasks and assigned T1 to Claude Code and T2 to Codex; they started concurrently. Claude Code completed T1 in about 60 s. Codex failed three times with an opaque "Reading prompt from stdin..." error and the task was **not** rerouted. Result: not applied, branch preserved. This run exposed the failover and Codex error defects in §2. |
| 2 (before fixes) | Same, new repository | Reproduced run 1. The engine log showed the Codex circuit breaker opening. |
| 3 (after fixes) | Add `clamp` and `chunk` utilities with `node:test` tests | Planner: Claude Code (44 s), 2 tasks, T1 to Claude Code and T2 to Codex, started together. Codex failed after 16 s with *"Codex is set to use 'gpt-6.2-sol', which your account cannot use. Change `model` in ~/.codex/config.toml"*. The task was rerouted to Claude Code at once (no retries), waited while Claude Code finished T1, then completed. The project's `npm test` failed on the combined result, and one repair pass ran. The engine reported `verified_success` and applied 5 files as uncommitted changes; the user's `scratch.txt` was untouched. |

Run 3 also exposed a real defect. The project's own `test` script (`node --test test/`, which does not work on Node 22) was the cause of the failing check. The repair pass "fixed" it by rewriting the script, and KeyStone then ran the rewritten script, which is a command an agent wrote. The repair step reused the check list it had detected before the repair. This is now fixed: checks are detected again after a repair, and a check whose script the repair rewrote stays failed and unverified, so nothing is applied. Regression test: `test_repair_that_rewrites_the_failing_check_script_is_not_run`.

Deterministic tests cover what real agents could not reliably be made to do on demand: concurrency timing, dependency ordering, usage limits, crashes, sign-in loss, output with no changes, unverified results recovered by the other agent, failure after repair, cancellation, planner failure and fallback, and refusal without isolation. The fake agents in those tests write real files in real worktrees; only the agent process is replaced.

## 7. Screenshots

SCREENSHOTS

## 8. Packaging

VSIX_SECTION

## 9. Limitations and blockers

- **Codex on the test machine**: blocked by the user's Codex model setting, as described in §1. Codex discovery, sign-in detection, planning-time assignment, failure classification, the indicator and failover were exercised for real; a successful Codex task was not. To verify Codex, change or remove `model` in `~/.codex/config.toml` and run `npm run test:host` again.
- **Check trust**: project checks run the project's own commands, which include tests the agents wrote, in the isolated integration worktree. That is the same trust level as running the tests yourself; it is not an operating-system sandbox. Scripts an agent added or changed are not run.
- **First run without a development checkout**: the packaged extension creates its Python environment with `pip` on first use, which needs network access once.
- **macOS and Linux**: the code paths are shared and platform-specific branches are covered by unit tests. Only Windows was run for real.
- **Screenshots** were captured from the Extension Development Host window only (by window handle, never the screen). During development, one full-screen probe image was taken by mistake. It was deleted immediately and was not used.
