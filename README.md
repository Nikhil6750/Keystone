# KeyStone

**Adaptive Multi-Agent Engineering Platform**

Bring the AI agents and models you already use. KeyStone turns them into a coordinated, verified engineering system. It provides one execution layer for subscribed coding agents and API models, with user-controlled teams, autonomous tool execution, isolated Git worktrees, bounded recovery, independent verification, integration, and routing evidence learned from verified results.

## Why KeyStone

Developers increasingly use several AI coding tools: Claude Code, Codex, other command-line agents, and API models such as those available through OpenRouter. Each normally runs as a separate system with its own execution context and result.

KeyStone gives them a common planning, routing, execution, verification, and integration layer. The user sets the goal and controls which agents are allowed; KeyStone coordinates the work and only reports verified success after required work has passed verification and been integrated.

## How it works

```text
Existing subscriptions                 API models
Claude Code / Codex / ...              OpenRouter
             \                            /
              \                          /
                         KeyStone
                            |
                   Goal + user controls
                            |
                    Planning / routing
                            |
                 Autonomous execution
                            |
                  Isolated Git worktrees
                            |
                   Tests + verification
                            |
                       Integration
                            |
                   VERIFIED_SUCCESS
                            |
               Learn from verified results
```

The planner turns the goal into a task graph with dependencies. The router assigns eligible agents, execution occurs in per-task worktrees, and quality gates verify the resulting files. KeyStone integrates the result into the working repository only after the required tasks succeed and verification passes.

## What is working today

| Area | Current behavior |
| --- | --- |
| Claude Code | Local CLI runtime with a headless readiness check and non-interactive execution. It has reached `VERIFIED_SUCCESS` in a real run. |
| Codex | Local CLI adapter using non-interactive JSONL execution in a writable task workspace. Readiness is checked before selection. |
| Antigravity | Local CLI adapter with a safe unattended probe. Installation or authentication alone is insufficient; it is excluded unless the probe can execute in the assigned directory and create the expected artifact. |
| Gemini CLI | An execution adapter and readiness path exist. Availability and capabilities depend on the locally installed and authenticated runtime. |
| OpenRouter | A real API execution agent with a bounded KeyStone tool loop. It can also be selected as the manager/planner with `--manager openrouter`. Execution readiness requires a successful tool-call probe from the configured model. |
| Selection | `AUTO`, `PREFERRED`, and `LOCKED` modes constrain the eligible execution pool. |
| Planning | Goals are decomposed into concrete tasks with explicit dependencies and declared file targets. Independent, non-overlapping tasks can run concurrently. |
| Isolation | Production execution uses per-task Git worktrees and a candidate integration worktree. |
| Health and recovery | Runtime failures update health state. Rerouting is bounded and considers readiness, circuit state, prior attempts, and the user-allowed pool. |
| Verification | Tests and other applicable quality gates run independently of the executing agent. Required tasks, verification, and final integration must all succeed before `VERIFIED_SUCCESS`. |
| Integration | Verified task commits are integrated into the candidate result and then into the working repository. An integration conflict is a failure, not a success. |
| CLI | The current interface is a small command-oriented CLI with `run`, `agents`, and `providers`. Default output is concise; `--verbose` exposes technical detail. |
| Learning | Execution and verification outcomes are stored as verified-history evidence. The router can use that evidence when ranking agents inside the allowed pool. |

Readiness is based on what a runtime can actually do. KeyStone does not mark an agent ready merely because its executable is installed, and it does not invent a model name when the runtime or configuration has not reported one.

## Real proof

A real OpenRouter execution has completed successfully with:

- **Model:** `inclusionai/ling-3.0-flash-vl:free`
- **Command:**

  ```powershell
  keystone run "Create hello.py that prints Hello from OpenRouter and add a test." --mode locked --agents openrouter
  ```

In that run, KeyStone verified OpenRouter as execution-ready, created three goal-specific tasks, and assigned them to the configured model. The model used KeyStone tools to write `hello.py` and `test_hello.py`, read the files, run the tests, inspect the Git diff and status, and complete the task work. KeyStone's separate quality checks passed, the changes were integrated, and the final result was `VERIFIED_SUCCESS`.

Claude Code has separately reached `VERIFIED_SUCCESS` in a real KeyStone run, including successful verification and integration into the canonical repository.

These are execution proofs, not claims that every provider model or local runtime has the same capabilities. Readiness is checked for the selected runtime and configuration.

## Quick start

KeyStone currently runs from a local checkout. It requires Python 3.12 or newer. The repository lockfile is managed with [uv](https://docs.astral.sh/uv/).

```powershell
cd C:\path\to\KeyStone\backend
python -m pip install uv
uv sync --frozen
.\.venv\Scripts\Activate.ps1
keystone --help
```

On macOS or Linux, activate the environment with `source .venv/bin/activate`. The examples below assume that environment is active; `uv run keystone ...` from `backend` is equivalent.

From any Git repository:

```powershell
cd C:\path\to\project
keystone agents --verify
keystone providers
```

To use OpenRouter, configure a key and model without placing the secret in the repository:

```powershell
$env:OPENROUTER_API_KEY="..."
$env:OPENROUTER_MODEL="inclusionai/ling-3.0-flash-vl:free"

keystone run "Build a small API with tests." --mode locked --agents openrouter
```

Other supported selection examples:

```powershell
# One local subscribed agent
keystone run "Fix the failing tests." --mode locked --agents claude

# A user-controlled team; routing and recovery stay inside this team
keystone run "Build a realtime web app." --mode preferred --agents claude,openrouter

# Let KeyStone select from ready agents
keystone run "Improve this project and add tests." --mode auto
```

Use `keystone agents --verify` to perform live readiness checks. `keystone providers` shows the manager/provider configuration and model identity available from current configuration.

## Modes

| Mode | Selection rule | Recovery rule |
| --- | --- | --- |
| `AUTO` | KeyStone selects from healthy, ready, allowed agents. | It may reroute to another eligible agent. |
| `PREFERRED` | The user supplies the allowed team with `--agents`. KeyStone ranks only that team. | It may reroute only within that team. |
| `LOCKED` | Exactly one execution agent must be selected. | No silent substitution or cross-agent failover. |

Verified historical performance can influence ranking inside the allowed pool. It does not override the user's team or lock, and it is not model retraining.

The current CLI excludes Antigravity from the default `AUTO` pool. It can be opted in with `--exclude none`, but it is still eligible only when its live readiness probe passes.

## Execution model

KeyStone keeps three identities separate:

- **Agent runtime:** the executable or API adapter doing the work, such as Claude Code, Codex, Antigravity, Gemini CLI, or the OpenRouter runtime.
- **Provider:** the service behind that runtime, such as Anthropic, OpenAI, Google, or OpenRouter.
- **Model:** the actual model identifier, when current configuration or runtime metadata reports it reliably.

A runtime name does not prove a provider or model identity. KeyStone reports a configured or observed model when it has one and otherwise leaves the identity unknown/default rather than fabricating it.

OpenRouter participates as an execution agent when the configured model passes a real readiness probe that requires a valid tool call. Once selected, the model works through KeyStone's bounded tool runtime inside its assigned worktree.

## OpenRouter tool execution

The OpenRouter execution agent can call:

- `list_files`
- `read_file`
- `write_file`
- `search_files`
- `run_command`
- `run_tests`
- `git_diff`

File operations resolve paths inside the assigned KeyStone worktree. Traversal and symlink escapes outside that worktree are rejected, and `.git` and `.keystone` are protected. Commands use an allowlist, run without a shell, enforce argument and path checks, and have time and output bounds. The overall model/tool loop is also bounded.

Verification remains separate from model execution: a model saying that work succeeded does not make it verified.

This confinement is not a full operating-system sandbox. Spawned programs are constrained by KeyStone's command and path controls, but a permitted program can have capabilities beyond file-tool confinement. Use an OS sandbox or container when the threat model requires process-level isolation.

## Learning from verified outcomes

KeyStone records execution outcomes and their independent verification outcomes. Its router can use this verified execution history as evidence when ranking otherwise eligible agents.

The central rule is:

```text
API success != verified success
```

Failed, timed-out, or verification-failed attempts do not become positive routing evidence. Work that completes and passes verification can improve future routing evidence. This is evidence-based routing from verified outcomes, not training or fine-tuning the underlying models.

## Failure and recovery

```text
Agent failure
    -> health state changes
    -> bounded reroute, when the selected mode allows it
    -> the same task continues with another eligible agent
    -> task dependencies remain enforced
```

KeyStone distinguishes conditions such as quota limits, authentication failures, unavailable runtimes, degraded health, and an open circuit. Recovery excludes the failed attempt and is capped; it cannot loop indefinitely. A dependent task does not run after a required dependency fails. `LOCKED` mode has no alternative-agent failover.

## CLI experience

Default output focuses on the goal and result:

```text
KEYSTONE

Using: OpenRouter · <model>
Mode: Locked

> Build ...

Planning...
✓ 3 tasks

● ...
✓ ... Done

Verifying...
✓ Verified
Integrating...
✓ Integrated

VERIFIED_SUCCESS
```

Add `--verbose` to `keystone run` for provider and model details, worktree paths, attempt numbers, routing and recovery decisions, and detailed verification and integration information.

## What KeyStone adds

Individual coding agents generally execute one session at a time. KeyStone adds a shared layer for:

- existing subscribed coding agents and API models
- user-controlled teams and selection boundaries
- task decomposition and multi-agent orchestration
- health-aware, bounded failover
- isolated task execution in Git worktrees
- independent quality checks and verification
- integration guarded by verified success
- evidence-based routing from verified outcomes

## Current limitations

- Antigravity safe unattended execution is environment-dependent. It is excluded unless its headless readiness probe passes in a throwaway working directory.
- Gemini CLI has an adapter, but readiness and behavior depend on the installed, authenticated runtime and have not been established as a universal capability.
- Provider and model capabilities vary. OpenRouter execution requires a configured model that genuinely passes the tool-call probe.
- KeyStone's API-model command confinement is not a full operating-system sandbox.
- Some model names are known only from runtime configuration until the runtime reports actual model metadata.
- The current CLI is command-oriented. A persistent interactive shell or terminal UI is not part of the current product.
- A ready runtime can still encounter quota, authentication, network, or provider failures during execution; bounded recovery applies only when another eligible agent is allowed.

## Architecture

```text
CLI
 |
 v
Team / provider configuration
 |
 v
Planner / task graph
 |
 v
Router + verified-history evidence
 |
 v
Execution adapters
 |
 v
Per-task Git worktrees
 |
 v
Quality / verification
 |
 v
Integration
 |
 v
Learning evidence
```

The backend is under `backend/`, the optional web client is under `frontend/`, and the VS Code extension is under `vscode-extension/`. The command-line runtime is the documented product path here.

## Development and testing

Backend development uses the locked environment in `backend/`:

```powershell
cd backend
uv sync --frozen
uv run pytest
uv run ruff check .
uv run mypy app
```

To run the backend API during development:

```powershell
cd backend
Copy-Item .env.example .env
uv run uvicorn app.main:app --reload
```

The API listens on `http://localhost:8000`; `GET /api/v1/health` is its liveness endpoint.

The repository also contains a frontend. Its local development commands are:

```powershell
cd frontend
npm ci
npm run dev
```

For the full local service stack:

```powershell
docker compose up -d
```

Validation combines focused unit and integration tests with real runtime proofs. The engine must not return `VERIFIED_SUCCESS` while required work is unresolved, verification has failed, or final integration has conflicted. See [backend/DEVELOPMENT.md](backend/DEVELOPMENT.md) for backend workflow details.

## License

See [LICENSE](LICENSE).
