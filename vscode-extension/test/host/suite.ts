/**
 * Extension-host suite: runs inside a real VS Code window (see runHost.ts).
 * Uses the real engine and, when KEYSTONE_HOST_REAL=1, the locally installed
 * Claude Code / Codex CLIs. Nothing here is mocked.
 */
import * as assert from 'assert';
import * as fs from 'fs';
import * as path from 'path';
import * as vscode from 'vscode';
import type { KeystoneTestApi } from '../../src/extension';
import type { AppSnapshot, RunMessage, RunView } from '../../src/shared/protocol';

const EXTENSION_ID = 'keystone-ai.keystone-vscode-extension';
const workspace = process.env.KEYSTONE_HOST_WORKSPACE ?? '';
const markers = process.env.KEYSTONE_HOST_MARKERS ?? '';
const real = process.env.KEYSTONE_HOST_REAL === '1';
const shots = process.env.KEYSTONE_HOST_SHOTS === '1';

type Test = { name: string; fn: () => Promise<void> };
const tests: Test[] = [];
function test(name: string, fn: () => Promise<void>): void {
  tests.push({ name, fn });
}

let api: KeystoneTestApi;
const snap = (): AppSnapshot => api.controller.snapshot();

async function waitFor<T>(what: string, probe: () => T | undefined | null | false, timeoutMs: number): Promise<T> {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const value = probe();
    if (value) {
      return value;
    }
    if (Date.now() > deadline) {
      throw new Error(`timed out after ${Math.round(timeoutMs / 1000)}s waiting for ${what}`);
    }
    await new Promise((resolve) => setTimeout(resolve, 300));
  }
}

function runs(): RunView[] {
  return snap()
    .conversation.messages.filter((m): m is RunMessage => m.role === 'run')
    .map((m) => m.run);
}

function lastRun(): RunView {
  const all = runs();
  assert.ok(all.length > 0, 'no run in the conversation');
  return all[all.length - 1];
}

async function screenshot(name: string): Promise<void> {
  if (!shots) {
    return;
  }
  // Let the webview paint the latest snapshot first.
  await new Promise((resolve) => setTimeout(resolve, 1200));
  fs.writeFileSync(path.join(markers, `request-${name}`), '');
  const done = path.join(markers, `done-${name}`);
  try {
    await waitFor(`screenshot ${name}`, () => fs.existsSync(done), 30_000);
    console.log(`  screenshot ${name}: exit ${fs.readFileSync(done, 'utf8')}`);
  } catch (err) {
    console.log(`  screenshot ${name} not taken: ${(err as Error).message}`);
  }
}

function describeRun(run: RunView): string {
  return JSON.stringify({
    phase: run.phase,
    verdict: run.verdict,
    planner: run.planner,
    singleAgent: run.singleAgent,
    agentsUsed: run.agentsUsed,
    tasks: run.tasks.map((t) => `${t.key}:${t.agent}:${t.state}`),
    files: run.filesApplied,
    checks: run.checks.map((c) => `${c.name}:${c.status}`),
    issues: run.issueCodes,
    error: run.errorMessage,
  });
}

/** Send a prompt and wait for its run to reach a final state. */
async function runPrompt(text: string, timeoutMs: number, onRunning?: () => void): Promise<RunView> {
  const before = runs().length;
  await api.controller.send(text, []);
  let sawRunning = false;
  await waitFor(
    `run for "${text.slice(0, 40)}..." to finish`,
    () => {
      if (!sawRunning && runs().length > before && lastRun().tasks.some((t) => t.state === 'running')) {
        sawRunning = true;
        onRunning?.();
      }
      return runs().length > before && !snap().busy && lastRun().finishedAt !== null;
    },
    timeoutMs,
  );
  const run = lastRun();
  console.log(`  run: ${describeRun(run)}`);
  return run;
}

// ---------------------------------------------------------------- tests

test('activates and exposes the controller', async () => {
  const extension = vscode.extensions.getExtension<KeystoneTestApi>(EXTENSION_ID);
  assert.ok(extension, `extension ${EXTENSION_ID} is not installed in the host`);
  api = await extension.activate();
  assert.ok(api.controller && api.backend && api.provider);
});

test('registers every contributed command', async () => {
  const contributed = (vscode.extensions.getExtension(EXTENSION_ID)!.packageJSON.contributes.commands as { command: string }[]).map(
    (c) => c.command,
  );
  const registered = new Set(await vscode.commands.getCommands(true));
  const missing = contributed.filter((c) => !registered.has(c));
  assert.deepStrictEqual(missing, []);
});

test('keystone.focus opens the KeyStone view', async () => {
  await vscode.commands.executeCommand('keystone.focus');
  await waitFor('webview view to resolve', () => api.provider.resolved, 30_000);
});

test('starts the local engine', async () => {
  const engine = await waitFor(
    'engine ready',
    () => (snap().engine.state === 'ready' || snap().engine.state === 'error' ? snap().engine : null),
    180_000,
  );
  assert.strictEqual(engine.state, 'ready', `engine: ${engine.message} ${engine.hint ?? ''}`);
  assert.ok(api.backend.pid, 'engine pid unknown');
});

test('discovers Claude Code and Codex from their real CLIs', async () => {
  await api.controller.refreshAgents(true);
  const agents = await waitFor('agent status', () => (snap().agents.length === 2 ? snap().agents : null), 60_000);
  for (const agent of agents) {
    console.log(`  ${agent.label}: ${agent.state} - ${agent.detail}`);
  }
  assert.deepStrictEqual(agents.map((a) => a.id).sort(), ['claude_code', 'codex']);
  if (real) {
    assert.ok(agents.some((a) => a.state === 'ready'), 'a real run needs at least one ready agent');
  }
});

test('reports the workspace as ready', async () => {
  const ws = await waitFor('workspace preflight', () => (snap().workspace.state !== 'none' ? snap().workspace : null), 30_000);
  assert.strictEqual(ws.state, 'ready', ws.message);
  await screenshot('01-empty-state');
});

test('real run: plans, executes, verifies and applies a change', async () => {
  if (!real) {
    console.log('  skipped (KEYSTONE_HOST_REAL != 1)');
    return;
  }
  const prompt =
    'Create a file NOTES.md containing the heading "# Notes" followed by one sentence that describes ' +
    'this project. Do not change any other file.';
  // A duplicate submit while the first is in flight must be ignored.
  const users = (): number => snap().conversation.messages.filter((m) => m.role === 'user').length;
  const before = users();
  const first = runPrompt(prompt, 15 * 60_000, () => void screenshot('02-running'));
  await api.controller.send(prompt, []);
  assert.strictEqual(users(), before + 1, 'duplicate submit was not ignored');
  const run = await first;

  assert.ok(run.verdict === 'completed' || run.verdict === 'partial', `verdict ${run.verdict}: ${run.errorMessage}`);
  assert.ok(run.filesApplied.includes('NOTES.md'), `files applied: ${run.filesApplied.join(', ')}`);
  const notes = fs.readFileSync(path.join(workspace, 'NOTES.md'), 'utf8');
  assert.match(notes, /# Notes/);
  assert.strictEqual(fs.readFileSync(path.join(workspace, 'scratch.txt'), 'utf8'), 'user work in progress\n', 'user file changed');
  await screenshot('03-completed');
});

test('real run: a follow-up uses the conversation context', async () => {
  if (!real) {
    return;
  }
  const run = await runPrompt(
    'Add a second line to the notes file you just created that says exactly: Follow-up works.',
    15 * 60_000,
  );
  assert.ok(run.verdict === 'completed' || run.verdict === 'partial', `verdict ${run.verdict}: ${run.errorMessage}`);
  const notes = fs.readFileSync(path.join(workspace, 'NOTES.md'), 'utf8');
  assert.match(notes, /Follow-up works\./);
  assert.match(notes, /# Notes/);
});

test('real run: stop cancels the run and applies nothing', async () => {
  if (!real) {
    return;
  }
  const target = path.join(workspace, 'docs', 'GUIDE.md');
  const before = runs().length;
  await api.controller.send(
    'Write a thorough docs/GUIDE.md user guide for this project with installation, usage and FAQ sections.',
    [],
  );
  // Stop while an agent is actually working on a task, not during planning.
  await waitFor(
    'a task to be running',
    () => runs().length > before && lastRun().tasks.some((t) => t.state === 'running'),
    5 * 60_000,
  );
  await new Promise((resolve) => setTimeout(resolve, 3_000));
  await api.controller.stop();
  await waitFor('cancelled run to settle', () => !snap().busy && lastRun().finishedAt !== null, 180_000);
  const run = lastRun();
  console.log(`  run: ${describeRun(run)}`);
  assert.strictEqual(run.verdict, 'cancelled');
  assert.ok(run.tasks.length > 0, 'the run had no tasks');
  assert.ok(
    run.tasks.every((t) => t.state === 'cancelled' || t.state === 'completed'),
    `tasks after Stop: ${run.tasks.map((t) => t.state).join(', ')}`,
  );
  assert.ok(!fs.existsSync(target), 'a cancelled run applied files');
  await screenshot('04-cancelled');
});

test('history keeps the conversation', async () => {
  const history = snap().history;
  assert.ok(history.length >= 1, 'no conversation saved');
});

// ---------------------------------------------------------------- runner

export async function run(): Promise<void> {
  const failures: string[] = [];
  for (const t of tests) {
    const started = Date.now();
    try {
      await t.fn();
      console.log(`ok   ${t.name} (${((Date.now() - started) / 1000).toFixed(1)}s)`);
    } catch (err) {
      failures.push(t.name);
      console.log(`FAIL ${t.name}: ${(err as Error).stack ?? err}`);
      if (!api) {
        break;
      }
    }
  }
  const resultFile = process.env.KEYSTONE_HOST_RESULT;
  if (resultFile) {
    fs.writeFileSync(resultFile, JSON.stringify({ enginePid: api?.backend.pid ?? null, failures }));
  }
  console.log(`${tests.length - failures.length}/${tests.length} host tests passed`);
  if (failures.length > 0) {
    throw new Error(`${failures.length} host test(s) failed: ${failures.join('; ')}`);
  }
}
