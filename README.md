# KeyStone

**Claude Code and Codex, working together, inside VS Code.**

KeyStone is a VS Code extension. Open a project, open the KeyStone view, and describe what you want. KeyStone plans the work, gives each task to Claude Code or Codex, runs independent tasks at the same time in isolated Git worktrees, checks the combined result, and only then writes it into your project as ordinary uncommitted changes you can review.

There is no KeyStone account, website, or cloud service. KeyStone runs on your machine and uses the Claude Code and Codex CLIs you already have, signed in with your own accounts.

## Requirements

| | |
| --- | --- |
| VS Code | 1.85 or newer |
| Python | 3.12 or newer, available as `py` (Windows), `python3` or `python`, for KeyStone's local engine |
| Git | Any recent version. Projects must be Git repositories with at least one commit. |
| Agents | [Claude Code](https://docs.anthropic.com/en/docs/claude-code) (`claude`) and/or [Codex CLI](https://github.com/openai/codex) (`codex`), installed and signed in. One is enough; both is better. |

Windows is the primary platform. macOS and Linux use the same code paths.

## Install

KeyStone is not published to the Marketplace. Install the packaged extension from a local build:

```powershell
cd vscode-extension
npm ci
npm --prefix webview ci
npm run package          # builds and writes keystone-vscode-extension-<version>.vsix
code --install-extension keystone-vscode-extension-0.2.4.vsix
```

Open a trusted Git project in regular VS Code and click **KeyStone** in the left Activity Bar. Reload the project window if VS Code asks after installation.

On first use, KeyStone creates a private Python environment for its engine in VS Code's extension storage and installs its pinned dependencies with `pip`. That takes about a minute and needs network access once. If you want to use an interpreter you manage yourself, set `keystone.pythonPath`.

## Using it

1. Open the root of a trusted Git repository with at least one commit.
2. Open **KeyStone** in the Activity Bar. The agent indicators show sign-in, execution readiness and any provider limit observed during a run. Click an indicator for details and actions.
3. Type what you want and press **Enter** (**Shift+Enter** for a new line). Type `@` to reference files.

During a run you see, inline in the conversation:

- the plan, grouped by agent;
- each task's real state: Queued, Waiting for dependency, Running, Reviewing, Integrating, Completed, Failed or Cancelled;
- short activity lines, with full logs collapsed.

When it finishes you get a summary: what was done, which agent did what, the files changed (click to open), the project checks that ran, and anything left unresolved. **Review changes** opens the Source Control view; **Retry failed tasks** and follow-up messages continue in the same conversation with its context.

**Stop** cancels the run. Agent processes are terminated and nothing is written to your project.

Conversations are saved per workspace. Use the history button to reopen or delete them.

### Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `keystone.agents` | `auto` | `auto` uses every ready agent. `claude_code` or `codex` limits KeyStone to one. |
| `keystone.codexModel` | empty | Sets the Codex CLI model for planning and task execution. Leave blank to use the CLI configuration. Restart the engine after changing this setting. |
| `keystone.runProjectChecks` | `true` | Run the project's own test, typecheck, lint and build scripts on the combined result before applying it. |
| `keystone.pythonPath` | empty | Advanced: the Python 3.12+ interpreter for the engine. |

## How it works

```text
VS Code extension (TypeScript host + React webview)
        |  loopback HTTP + server-sent events, per-window bearer token
        v
KeyStone engine (Python, one process per VS Code window)
        |
        |-- plan      an installed agent plans read-only; deterministic fallback
        |-- assign    Claude Code: architecture, frontend, refactors
        |             Codex: backend, tests, debugging, review
        |-- execute   one Git worktree per task, up to one task per agent at a time,
        |             dependencies respected
        |-- recover   agent failure (unavailable, signed out, usage limit, crash)
        |             -> the task moves to the other agent; bounded retries
        |-- verify    each task must change what it was asked to change;
        |             the project's own checks run on the combined result;
        |             one bounded repair pass if they fail
        `-- deliver   all-or-nothing, as uncommitted changes in your working tree
```

- **Agents** run through their real CLIs: `claude -p --output-format json` and `codex exec --json`, with the prompt on stdin. KeyStone never reads, copies or stores their credentials. It asks each CLI for its own version and sign-in status, and reports what the CLI reports.
- Agents work in separate Git worktrees under `.keystone/worktrees/`. Delivery leaves the index and branch tip in place. KeyStone keeps a recoverable branch if it detects a delivery conflict or the candidate fails verification.
- **Exit code 0 is not success.** A task counts as done only when it changed files and its result was integrated. The run is *Completed* only when the required tasks succeeded, the project checks passed, and the result was applied. Otherwise it is reported as *Partial*, *Blocked* or *Failed*, and says why.
- Project checks include existing `package.json` scripts (`typecheck`, `lint`, `test`, `build`), Python tests (pytest or unittest), `cargo test` and `go test`. They run in the Codex CLI's command sandbox without using a model call. KeyStone reports changed or newly added package scripts for manual review.
- **When an agent is unavailable**, KeyStone runs in single-agent mode and says so. If neither agent is available, it stops before starting and explains what to fix.
- **The engine** listens on `127.0.0.1` only, on a random port, and requires a random token generated for each VS Code window. It exits when its VS Code window closes.

## Troubleshooting

| What you see | What to do |
| --- | --- |
| *KeyStone needs Python 3.12 or newer, and none was found.* | Install Python 3.12+ or set `keystone.pythonPath`, then run **KeyStone: Restart Engine**. |
| An agent shows *Signed out* | Click it, or run **KeyStone: Sign In to Claude Code / Codex**, finish sign-in in the terminal, then **Recheck**. |
| An agent shows *Usage limited* | That provider's limit was reached. KeyStone uses the other agent until it is available again. |
| Codex reports a model your account cannot use | Set **KeyStone: Codex Model** to an account-supported model and run **KeyStone: Restart Engine**. `gpt-6-astra` was verified with Codex CLI 0.155.1 on the release test account. |
| *This folder is not a Git repository* | KeyStone needs Git to keep your work safe. Use the offered action to run `git init` (it asks first), or open a repository. |
| A run is *Blocked* with a preserved branch | The result was not applied (a check failed, or it would have overwritten your changes). Inspect the branch, or use **Apply unverified changes…** after reviewing it. |

**KeyStone: Show Logs** opens the KeyStone output channel. Secrets are redacted from it.

## Command-line interface

The engine also has a command-line interface. It can use additional runtimes, such as OpenRouter, which the extension does not use:

```powershell
cd backend
uv sync --frozen
uv run keystone agents --verify
uv run keystone run "Fix the failing tests." --mode locked --agents claude
```

See [backend/DEVELOPMENT.md](backend/DEVELOPMENT.md).

## Development and testing

```powershell
# Engine
cd backend
uv sync --frozen
uv run pytest            # full backend suite
uv run ruff check app tests
uv run ruff format --check app tests
uv run mypy app

# Extension
cd vscode-extension
npm ci; npm --prefix webview ci
npm run typecheck
npm test                 # host unit tests (node:test) + webview tests (vitest)
npm run test:host        # real VS Code Extension Development Host + real engine + real agents
```

For development, the extension uses `backend/.venv` from the checkout when it exists. Press **F5** in `vscode-extension` to launch an Extension Development Host.

`npm run test:host` starts a real VS Code with an isolated profile against a throw-away Git repository and performs real agent runs. It uses your Claude Code and Codex sign-ins and counts against their usage.

See the [release certification](docs/FINAL_CERTIFICATION_REPORT.md) and the [three-minute demo](docs/DEMO_GUIDE.md).

## Limitations

- KeyStone is only as available as the agents behind it. Provider usage limits, sign-in expiry and model availability are reported, not worked around.
- Automatic project checks require a Codex CLI with command sandbox support even when Claude Code is the selected provider. The Windows release was verified with CLI 0.155.1. Checks need their project dependencies available locally.
- KeyStone uses the first project in a multi-root workspace. Open a repository on its own to work on it directly.
- Very large tasks are bounded by each agent CLI's own timeouts and limits.
- `frontend/` and the Docker compose stack are older, optional parts of the repository and are not used by the extension.

## License

See [LICENSE](LICENSE).
