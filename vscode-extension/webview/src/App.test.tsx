import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { beforeEach, describe, expect, it } from 'vitest';
import type { AppSnapshot, HostToWebview } from '@shared/protocol';
import App from './App';
import { posted } from './test/setup';
import { agent, run, snapshot, task } from './test/fixtures';

function emit(message: HostToWebview) {
  act(() => {
    window.dispatchEvent(new MessageEvent('message', { data: message }));
  });
}

function show(snap: AppSnapshot) {
  emit({ type: 'snapshot', snapshot: snap });
}

function sent() {
  return posted.filter((m) => (m as { type: string }).type === 'send');
}

function withRun(r = run(), busy = false): AppSnapshot {
  return snapshot({
    busy,
    conversation: {
      id: 'c1',
      title: 'x',
      createdAt: '',
      updatedAt: '',
      messages: [
        { role: 'user', id: 'u1', text: 'Add a dark mode toggle', references: [], at: '' },
        { role: 'run', id: 'r1', run: r },
      ],
    },
  });
}

beforeEach(() => {
  posted.length = 0;
});

describe('App', () => {
  it('asks the host for state on load and shows a loading state until it arrives', () => {
    render(<App />);
    expect(posted).toContainEqual({ type: 'ready' });
    expect(screen.getByText(/Loading KeyStone/)).toBeInTheDocument();
  });

  it('shows the empty state copy', () => {
    render(<App />);
    show(snapshot());
    expect(screen.getByRole('heading', { name: 'KeyStone' })).toBeInTheDocument();
    expect(screen.getByText('Claude Code and Codex, working together.')).toBeInTheDocument();
    expect(screen.getByText('What would you like to build?')).toBeInTheDocument();
  });

  it('shows compact agent indicators with real state and a sign-in action', () => {
    render(<App />);
    show(snapshot({ agents: [agent('claude_code'), agent('codex', 'signed_out')] }));
    const codex = screen.getByRole('button', { name: 'Codex: Signed out' });
    expect(screen.getByRole('button', { name: 'Claude Code: Signed in' })).toBeInTheDocument();
    fireEvent.click(codex);
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(posted).toContainEqual({ type: 'connectAgent', agent: 'codex' });
  });

  it('sends on Enter, inserts a newline on Shift+Enter, and prevents duplicate submits', () => {
    render(<App />);
    show(snapshot());
    const box = screen.getByLabelText('Message KeyStone') as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: 'Build a settings page' } });
    fireEvent.keyDown(box, { key: 'Enter', shiftKey: true });
    expect(sent()).toHaveLength(0);
    fireEvent.keyDown(box, { key: 'Enter' });
    expect(sent()).toEqual([{ type: 'send', text: 'Build a settings page', references: [] }]);
    // A second Enter before the host reports busy must not submit again.
    fireEvent.change(box, { target: { value: 'again' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    expect(sent()).toHaveLength(1);
  });

  it('turns Send into Stop while a run is active', () => {
    render(<App />);
    show(withRun(run(), true));
    fireEvent.click(screen.getByRole('button', { name: 'Stop' }));
    expect(posted).toContainEqual({ type: 'stop' });
    expect(screen.queryByRole('button', { name: 'Send' })).not.toBeInTheDocument();
  });

  it('disables sending with a clear reason when no agent is ready', () => {
    render(<App />);
    show(snapshot({ agents: [agent('claude_code', 'not_installed'), agent('codex', 'signed_out')] }));
    const box = screen.getByLabelText('Message KeyStone');
    expect(box).toHaveAttribute('placeholder', 'Open an agent status for details');
    fireEvent.change(box, { target: { value: 'hello' } });
    expect(screen.getByRole('button', { name: 'Send' })).toBeDisabled();
  });

  it('renders the plan grouped by agent with real task states', () => {
    render(<App />);
    show(
      withRun(
        run({
          tasks: [
            task('T1', { title: 'Build toggle component', state: 'running' }),
            task('T2', { title: 'Add theme tests', agent: 'codex', plannedAgent: 'codex', state: 'waiting', waitingReason: 'Waiting for dependency', dependsOn: ['T1'] }),
            task('T3', { title: 'Persist preference', state: 'completed' }),
          ],
        }),
        true,
      ),
    );
    expect(screen.getByText('I have divided this request into three tasks.')).toBeInTheDocument();
    expect(screen.getByText('Claude Code', { selector: '.agent-group-header' })).toBeInTheDocument();
    expect(screen.getByText('Codex', { selector: '.agent-group-header' })).toBeInTheDocument();
    expect(screen.getByText('Waiting for dependency')).toBeInTheDocument();
    expect(screen.getByText('Running')).toBeInTheDocument();
    expect(screen.getByText('Integrate results')).toBeInTheDocument();
    expect(screen.getByText('Working: 1 task running')).toBeInTheDocument();
    // Expand a task to see its details.
    fireEvent.click(screen.getByRole('button', { name: /Add theme tests/ }));
    expect(screen.getByText('Build toggle component', { selector: 'div' })).toBeInTheDocument();
  });

  it('shows single-agent mode explicitly', () => {
    render(<App />);
    show(withRun(run({ singleAgent: true, unavailableNote: 'Single-agent mode: Codex is unavailable (Not signed in).' }), true));
    expect(screen.getByText(/Single-agent mode: Codex is unavailable/)).toBeInTheDocument();
  });

  it('summarizes a verified completion with files, checks and review action', () => {
    render(<App />);
    show(
      withRun(
        run({
          phase: 'finished',
          verdict: 'completed',
          finishedAt: '2026-01-01T00:01:05.000Z',
          tasks: [
            task('T1', { title: 'Build toggle', state: 'completed', summary: 'Added Toggle.tsx.', filesChanged: ['src/Toggle.tsx'] }),
            task('T2', { title: 'Write tests', state: 'completed', agent: 'codex', plannedAgent: 'codex' }),
          ],
          filesApplied: ['src/Toggle.tsx', 'src/Toggle.test.tsx'],
          checks: [{ name: 'test', command: 'npm run test', status: 'passed', exitCode: 0, durationSeconds: 2.5, outputTail: '' }],
        }),
      ),
    );
    expect(screen.getByText('Completed and verified')).toBeInTheDocument();
    expect(screen.getByText(/Claude Code: 1 task · Codex: 1 task/)).toBeInTheDocument();
    expect(screen.getByText('npm run test')).toBeInTheDocument();
    expect(screen.getByText('1m 5s')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Open src/Toggle.test.tsx' }));
    expect(posted).toContainEqual({ type: 'openFile', path: 'src/Toggle.test.tsx' });
    fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    expect(posted).toContainEqual({ type: 'reviewChanges', files: ['src/Toggle.tsx', 'src/Toggle.test.tsx'] });
    expect(screen.queryByRole('button', { name: 'Retry failed tasks' })).not.toBeInTheDocument();
  });

  it('shows failures, remaining issues and recovery actions', () => {
    render(<App />);
    show(
      withRun(
        run({
          phase: 'finished',
          verdict: 'partial',
          finishedAt: '2026-01-01T00:00:30.000Z',
          errorMessage: 'The combined changes did not pass the project checks, even after one repair attempt.',
          preservedBranch: 'keystone/abc/candidate',
          issueCodes: ['INTEGRATION_CHECKS_FAILED'],
          tasks: [
            task('T1', { title: 'Build toggle', state: 'completed' }),
            task('T2', { title: 'Write tests', state: 'failed', error: 'tests failed', agent: 'codex' }),
          ],
          checks: [{ name: 'test', command: 'npm test', status: 'failed', exitCode: 1, durationSeconds: 1, outputTail: '1 failing' }],
        }),
      ),
    );
    expect(screen.getByText('Partially completed')).toBeInTheDocument();
    expect(screen.getByText(/did not pass the project checks/)).toBeInTheDocument();
    const issues = screen.getByText('Remaining issues').parentElement!;
    expect(within(issues).getByText(/Write tests: failed — tests failed/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Retry failed tasks' }));
    expect(posted).toContainEqual({ type: 'retryFailed', runId: 'run1' });
    fireEvent.click(screen.getByRole('button', { name: 'Apply unverified changes…' }));
    expect(posted).toContainEqual({ type: 'applyPreservedBranch', branch: 'keystone/abc/candidate' });
  });

  it('shows an engine error with retry and log actions', () => {
    render(<App />);
    show(snapshot({ engine: { state: 'error', message: 'KeyStone needs Python 3.12 or newer.', hint: 'Install Python.' } }));
    expect(screen.getByRole('alert')).toHaveTextContent('KeyStone needs Python 3.12 or newer.');
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(posted).toContainEqual({ type: 'retryEngine' });
  });

  it('offers to initialize git for a non-git folder', () => {
    render(<App />);
    show(
      snapshot({
        workspace: { state: 'not_git', name: 'demo', message: 'This folder is not a Git repository.', branch: null, dirtyCount: 0, action: 'init_git' },
      }),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Initialize Git…' }));
    expect(posted).toContainEqual({ type: 'workspaceAction', action: 'init_git' });
  });

  it('references files through @ suggestions and sends them with the prompt', () => {
    render(<App />);
    show(snapshot());
    const box = screen.getByLabelText('Message KeyStone') as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: 'Fix @app', selectionStart: 8 } });
    const request = posted.find((m) => (m as { type: string }).type === 'suggestReferences') as { requestId: number; query: string };
    expect(request.query).toBe('app');
    emit({ type: 'referenceSuggestions', requestId: request.requestId, items: ['src/app.ts', 'src/app.css'] });
    fireEvent.keyDown(box, { key: 'Enter' });
    expect(screen.getByText('src/app.ts', { selector: '.chip' })).toBeInTheDocument();
    expect(sent()).toHaveLength(0);
    fireEvent.change(box, { target: { value: 'Fix the bug', selectionStart: 11 } });
    fireEvent.keyDown(box, { key: 'Enter' });
    expect(sent()).toEqual([{ type: 'send', text: 'Fix the bug', references: ['src/app.ts'] }]);
  });

  it('opens history and switches conversations', () => {
    render(<App />);
    show(snapshot({ history: [{ id: 'old1', title: 'Earlier work', updatedAt: new Date().toISOString(), messageCount: 2 }] }));
    emit({ type: 'showHistory', open: true });
    fireEvent.click(screen.getByRole('button', { name: /^Earlier work/ }));
    expect(posted).toContainEqual({ type: 'openConversation', id: 'old1' });
  });
});
